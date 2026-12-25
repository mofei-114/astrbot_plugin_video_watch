"use strict";

(() => {
  /* ========================================================================
     1. Utilities & XSS-Safe Helpers
     ======================================================================== */

  const $ = (id) => document.getElementById(id);

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[ch]));
  }

  function safeHttpUrl(raw) {
    if (typeof raw !== "string") return "";
    const trimmed = raw.trim();
    if (!trimmed) return "";
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        return parsed.href;
      }
    } catch (_err) {
      return "";
    }
    return "";
  }

  const COVER_HTTPS_UPGRADE_SUFFIXES = [
    "hdslb.com",
    "bilibili.com",
    "bilivideo.com",
    "bilivideo.cn",
    "biliimg.com",
    "douyinpic.com",
    "byteimg.com",
    "bytedance.com",
    "pstatp.com",
    "snssdk.com",
    "iesdouyin.com",
    "amemv.com",
    "ibytedtos.com",
    "douyincdn.com",
    "zjcdn.com",
  ];

  function normalizeCoverUrl(raw) {
    if (typeof raw !== "string") return "";
    let trimmed = raw.trim();
    if (!trimmed) return "";
    if (trimmed.startsWith("//")) {
      trimmed = `https:${trimmed}`;
    }
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
        return "";
      }
      const host = String(parsed.hostname || "").toLowerCase().replace(/\.$/, "");
      if (
        parsed.protocol === "http:"
        && COVER_HTTPS_UPGRADE_SUFFIXES.some((sfx) => host === sfx || host.endsWith(`.${sfx}`))
      ) {
        parsed.protocol = "https:";
      }
      return parsed.href;
    } catch (_err) {
      return "";
    }
  }

  function safeCoverDataUri(raw) {
    if (typeof raw !== "string") return "";
    const trimmed = raw.trim();
    if (/^data:image\/(png|jpeg|jpg|webp|gif|avif);base64,[A-Za-z0-9+/=\s]+$/i.test(trimmed)) {
      return trimmed;
    }
    return "";
  }

  function safeQrDataUri(raw) {
    if (typeof raw !== "string") return "";
    const trimmed = raw.trim();
    if (/^data:image\/(png|jpeg|jpg|webp|svg\+xml);base64,[A-Za-z0-9+/=\s]+$/i.test(trimmed)) {
      return trimmed;
    }
    return safeHttpUrl(trimmed);
  }

  function deepClone(obj) {
    try {
      return JSON.parse(JSON.stringify(obj ?? {}));
    } catch (_err) {
      return {};
    }
  }

  function getNested(obj, path, fallback) {
    if (!obj || typeof obj !== "object") return fallback;
    const parts = String(path).split(".");
    let cur = obj;
    for (const part of parts) {
      if (cur == null || typeof cur !== "object" || !(part in cur)) {
        return fallback;
      }
      cur = cur[part];
    }
    return cur === undefined ? fallback : cur;
  }

  function setNested(obj, path, value) {
    const parts = String(path).split(".");
    let cur = obj;
    for (let i = 0; i < parts.length - 1; i += 1) {
      const key = parts[i];
      if (!cur[key] || typeof cur[key] !== "object" || Array.isArray(cur[key])) {
        cur[key] = {};
      }
      cur = cur[key];
    }
    cur[parts[parts.length - 1]] = value;
  }

  function parseListText(text) {
    return String(text || "")
      .split(/[\n,，、]+/)
      .map((item) => item.trim())
      .filter(Boolean);
  }

  function formatDuration(seconds) {
    const num = Number(seconds);
    if (!Number.isFinite(num) || num <= 0) return "";
    const total = Math.max(1, Math.round(num));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const pad = (v) => String(v).padStart(2, "0");
    return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
  }

  function formatCountdown(seconds) {
    const s = Math.max(0, Math.ceil(Number(seconds) || 0));
    if (s >= 3600) {
      const h = Math.floor(s / 3600);
      const m = Math.floor((s % 3600) / 60);
      return `${h} 小时 ${m} 分钟`;
    }
    if (s >= 60) {
      const m = Math.floor(s / 60);
      const rem = s % 60;
      return `${m} 分 ${rem} 秒`;
    }
    return `${s} 秒`;
  }

  function formatCapDisplay(val) {
    const n = Number(val);
    if (!Number.isFinite(n)) return String(val ?? "");
    return n < 0 ? "不限" : String(Math.floor(n));
  }

  function formatRelativeTime(value) {
    if (!value) return "";
    let ts = Number(value);
    if (Number.isFinite(ts) && ts > 0) {
      if (ts < 1e12) ts *= 1000;
    } else {
      const parsed = Date.parse(String(value));
      if (!Number.isFinite(parsed)) return String(value);
      ts = parsed;
    }
    const diffSec = Math.floor((Date.now() - ts) / 1000);
    if (diffSec < 60) return "刚刚";
    if (diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`;
    if (diffSec < 86400) return `${Math.floor(diffSec / 3600)} 小时前`;
    const d = new Date(ts);
    const pad = (v) => String(v).padStart(2, "0");
    return `${d.getMonth() + 1}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function renderAvatar(el, avatarUrl, fallbackLabel) {
    if (!el) return;
    const letter = String(fallbackLabel || "?").trim().slice(0, 1).toUpperCase() || "?";
    const safeUrl = safeHttpUrl(avatarUrl);
    el.textContent = "";
    if (!safeUrl) {
      el.textContent = letter;
      return;
    }
    const img = document.createElement("img");
    img.src = safeUrl;
    img.alt = letter;
    img.referrerPolicy = "no-referrer";
    img.loading = "lazy";
    img.addEventListener("error", () => {
      el.textContent = letter;
    });
    el.appendChild(img);
  }

  /* Friendly Zero-Jargon Translation Maps */
  const SHARE_MODE_LABELS = {
    off: "不发送",
    message_only: "只发感想",
    video_only: "只发视频",
    video_and_message: "视频 + 感想",
    card_only: "只发卡片",
    card_and_message: "卡片 + 聊天",
  };

  const BILI_QQ_MODE_LABELS = {
    smart_video_miniapp_link: "短视频直发 → 小程序卡片 → 链接",
    smart_miniapp_video_link: "小程序卡片优先（卡片 → 短 MP4 → 链接）",
    smart_video_or_link: "短视频直发 或纯净链接",
    link_only: "纯净链接 + 角色消息",
    off: "已关闭自动发 QQ",
  };

  const GATE_MODE_LABELS = {
    auto: "自动智能门禁",
    llm: "始终模型判断",
    off: "已关闭门禁",
  };

  const GATE_TIER_LABELS = {
    tier0: "零消耗硬规则拦截",
    tier1_llm: "轻量大脑实时判断",
    cache: "同状态缓存复用",
    standalone: "独立模式放行",
    disabled: "门禁已关闭",
    fallback_closed: "异常保守暂停",
    fallback_open: "异常降级放行",
  };

  function labelShareMode(mode) {
    return SHARE_MODE_LABELS[mode] || "未配置";
  }

  function labelBiliQqMode(mode) {
    return BILI_QQ_MODE_LABELS[mode] || BILI_QQ_MODE_LABELS.smart_video_miniapp_link;
  }

  function labelGateMode(mode) {
    return GATE_MODE_LABELS[mode] || "自动智能门禁";
  }

  function labelGateTier(tier) {
    return GATE_TIER_LABELS[tier] || "状态评估";
  }

  function labelPlatformPref(pref) {
    if (pref === "douyin") return "偏抖音";
    if (pref === "bilibili") return "偏哔哩哔哩";
    return "双平台随缘";
  }

  function labelPlatform(platform) {
    if (platform === "douyin") return "抖音";
    if (platform === "bilibili") return "哔哩哔哩";
    if (platform === "qq" || platform === "aiocqhttp") return "QQ";
    return "视频";
  }

  function labelWatchMode(mode) {
    const raw = String(mode || "").toLowerCase();
    if (!raw) return "智能理解";
    if (raw.includes("native_video") || raw.includes("stream")) return "原生视频直看";
    if (raw.includes("audio_cover_stt")) return "纯音轨 STT + 封面";
    if (raw.includes("audio_cover")) return "纯音轨 + 封面";
    if (raw.includes("stt")) return "多帧画面 + STT 转写";
    if (raw.includes("audio")) return "关键帧 + 音频";
    if (raw.includes("keyframe") || raw.includes("frame")) return "多帧画面 + 字幕";
    if (raw.includes("image") || raw.includes("note") || raw.includes("opus")) return "图文原图直看";
    if (raw.includes("meta") || raw.includes("text")) return "简介与热评理解";
    return "智能理解";
  }

  function resolveAudioStatusBadge(data) {
    const raw = String(data?.audio_status || "").toLowerCase();
    const mode = String(data?.mode_used || "").toLowerCase();
    const stt = String(data?.stt_status || "").toLowerCase();
    if (raw === "speech") return { text: "含清晰口播", cls: "mini-badge" };
    if (raw === "music_only") return { text: "纯配乐无口播", cls: "mini-badge" };
    if (raw === "silent") return { text: "无声画面", cls: "mini-badge" };
    if (raw === "inaudible") {
      if (mode === "keyframes_stt" || stt === "success") {
        return { text: "未直听音频 · STT 已转写", cls: "status-pill pill-info" };
      }
      if (stt === "empty") {
        return { text: "未听到音频 · STT 无口播", cls: "mini-badge" };
      }
      return { text: "未听到音频", cls: "mini-badge" };
    }
    return null;
  }

  function labelAudioStatus(status, modeUsed = "", sttStatus = "") {
    const badge = resolveAudioStatusBadge({
      audio_status: status,
      mode_used: modeUsed,
      stt_status: sttStatus,
    });
    return badge ? badge.text : "";
  }

  function labelWatchlistState(st) {
    const raw = String(st || "pending").toLowerCase();
    if (raw === "pending") return { text: "待看中", cls: "pill-info" };
    if (raw === "done") return { text: "已看过", cls: "pill-success" };
    if (raw === "skipped") return { text: "已跳过", cls: "pill-neutral" };
    if (raw === "expired") return { text: "已过期", cls: "pill-warning" };
    return { text: "已记录", cls: "pill-neutral" };
  }

  const PERSONA_AFFINITY_META = {
    love: { label: "超爱", cls: "is-love" },
    like: { label: "喜欢", cls: "is-like" },
    neutral: { label: "一般", cls: "is-neutral" },
    dislike: { label: "不感冒", cls: "is-dislike" },
  };

  function renderPersonaAffinityBadge(affinity) {
    const key = String(affinity || "").trim().toLowerCase();
    const meta = PERSONA_AFFINITY_META[key];
    if (!meta) return "";
    return `<span class="affinity-pill ${meta.cls}">${escapeHtml(meta.label)}</span>`;
  }

  function normalizeBiliMidClient(raw) {
    const text = String(raw || "").trim();
    if (!text) return "";
    const spaceMatch = text.match(/space\.bilibili\.com\/(\d{1,16})/i);
    if (spaceMatch) return spaceMatch[1];
    const uidMatch = text.match(/^(?:uid|mid)\s*[:：=]?\s*(\d{1,16})$/i);
    if (uidMatch) return uidMatch[1];
    if (/^\d{1,16}$/.test(text)) return text;
    return "";
  }

  const ALL_DECISION_SCENES = [
    "role_gate",
    "candidate_triage",
    "taste_and_gate",
    "comment_gate",
    "memory_recall",
    "digest_refresh",
  ];

  function normalizeDecisionScenes(raw) {
    if (raw === undefined || raw === null) return [...ALL_DECISION_SCENES];
    const arr = Array.isArray(raw) ? raw : [];
    const allowed = new Set(ALL_DECISION_SCENES);
    const chosen = new Set();
    for (const item of arr) {
      const s = String(item || "").trim();
      if (allowed.has(s)) chosen.add(s);
    }
    return ALL_DECISION_SCENES.filter((s) => chosen.has(s));
  }

  function isDecisionDisabledValue(raw) {
    const clean = String(raw || "").trim().toLowerCase();
    return clean === "__off__" || clean === "off" || clean === "disabled";
  }

  function formatDecisionOptionLabel(p) {
    if (!p || typeof p !== "object") return "未命名决策模型";
    const model = String(p.model || "").trim();
    const id = String(p.id || "").trim();
    const shortName = model || (id.includes("/") ? id.split("/").pop() : id) || "未命名决策模型";
    const tags = [];
    if (p.is_active) tags.push("默认");
    tags.push(p.supports_multimodal === true ? "多模态" : "纯文本");
    return `${shortName} · ${tags.join(" · ")}`;
  }

  function formatEmbeddingOptionLabel(p) {
    if (!p || typeof p !== "object") return "未命名向量模型";
    const model = String(p.model || "").trim();
    const id = String(p.id || "").trim();
    const full = formatProviderLabel(p) || "未命名向量模型";
    const shortBase = full.length > 26
      ? (model || (id.includes("/") ? id.split("/").pop() : id) || full)
      : full;
    const dimText = p.dim ? ` (${p.dim}维)` : "";
    return `${shortBase}${dimText}${p.is_active ? " · 默认" : ""}`;
  }

  function formatDecisionProviderLabel(p) {
    if (!p || typeof p !== "object") return "未命名决策模型";
    const base = String(p.display_label || "").trim()
      || (p.type && p.id && !String(p.id).includes("/") ? `${p.type}/${p.id}` : "")
      || formatProviderLabel(p)
      || "未命名决策模型";
    const model = String(p.model || "").trim();
    const withModel = model && !base.toLowerCase().includes(model.toLowerCase())
      ? `${base} (${model})`
      : base;
    const tags = [];
    if (p.is_active) tags.push("当前默认");
    tags.push(p.supports_multimodal === true ? "支持看封面图" : "纯文本");
    return `${withModel} · ${tags.join(" · ")}`;
  }

  function maskIdentifierClient(raw) {
    const s = String(raw ?? "").trim();
    if (!s) return "";
    if (s.includes("***")) return s;
    const parts = s.includes(":") ? s.split(":").filter(Boolean) : [s];
    const tail = String(parts[parts.length - 1] || s).trim();
    if (!tail) return "***";
    if (tail.length <= 2) return "***";
    if (tail.length <= 4) return `${tail.slice(0, 1)}***${tail.slice(-1)}`;
    return `${tail.slice(0, 2)}***${tail.slice(-2)}`;
  }

  function sanitizeReadableTargetName(target) {
    if (!target || typeof target !== "object") return "陪伴私聊对象";
    const raw = String(target.call_name || target.display_name || target.label || "").trim();
    const scrubbed = raw.replace(/\d{5,}/g, (m) => maskIdentifierClient(m)).trim();
    const withoutPureMask = scrubbed.replace(/^[\d*·•\-\s:：]+$/, "").trim();
    if (!withoutPureMask) {
      return target.is_core === true ? "核心主人" : "私聊对象";
    }
    return scrubbed;
  }

  function normalizeCompanionTargetIdList(raw) {
    const arr = Array.isArray(raw) ? raw : [];
    const out = [];
    const seen = new Set();
    for (const item of arr) {
      if (typeof item === "boolean" || (item && typeof item === "object")) continue;
      const clean = String(item ?? "").replace(/[\u0000-\u001f\u007f]/g, "").trim();
      if (!clean || seen.has(clean)) continue;
      seen.add(clean);
      out.push(clean);
    }
    return out;
  }

  function formatCompanionTargetOptionLabel(target) {
    if (!target || typeof target !== "object") return "陪伴私聊对象";
    const name = sanitizeReadableTargetName(target);
    const plat = labelPlatform(target.platform);
    const hasPlatPrefix = /^(QQ|抖音|B站|哔哩哔哩)\s*[·•\-:：]/.test(name) || name.includes("QQ");
    const masked = String(target.id_masked || "").trim() || maskIdentifierClient(target.id || target.umo);
    const baseCore = hasPlatPrefix ? name : `${name} · ${plat}私聊`;
    const base = masked && !baseCore.includes(masked) ? `${baseCore} (${masked})` : baseCore;
    const role = String(target.role_name || "").trim();
    const tags = [];
    if (target.is_core === true) tags.push("CORE · 核心主人");
    if (target.proactive_authorized === false || target.auth_status === "proactive_denied") tags.push("未授权主动联系");
    const tagSuffix = tags.length > 0 ? ` [${tags.join(" · ")}]` : "";
    return (role ? `${base}（角色：${role}）` : base) + tagSuffix;
  }

  function formatTimestampMmSs(seconds) {
    const num = Math.max(0, Math.floor(Number(seconds) || 0));
    const m = Math.floor(num / 60);
    const s = num % 60;
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }

  function scoreClass(score) {
    const n = Number(score);
    if (!Number.isFinite(n)) return "is-mid";
    if (n >= 7.5) return "is-high";
    if (n <= 4.5) return "is-low";
    return "is-mid";
  }

  function labelConfidence(conf) {
    const raw = String(conf || "").toLowerCase();
    if (raw === "high") return "信息完整";
    if (raw === "medium") return "常规准确";
    if (raw === "metadata_only") return "仅参考简介与字幕";
    if (raw === "low") return "仅参考简介";
    if (typeof conf === "number" && Number.isFinite(conf)) {
      return `可信度 ${Math.round(conf <= 1 ? conf * 100 : conf)}%`;
    }
    return "";
  }

  function labelHistoryState(state, verificationStatus, soleShare) {
    const raw = String(state || "").trim().toLowerCase();
    const verify = String(verificationStatus || "").trim().toLowerCase();
    const isNonSoleShare = soleShare === false || soleShare === 0;
    if (raw === "shared" && (verify === "pending" || verify === "under_review") && !isNonSoleShare) {
      return { text: "评论核验中", cls: "pill-info" };
    }
    if (raw === "watched" && (verify === "shadow_hidden" || verify === "deleted_or_filtered")) {
      return { text: "评论被吞 · 未送达", cls: "pill-danger" };
    }
    if (raw === "watched_silent" || raw.includes("silent")) return { text: "静默自刷", cls: "pill-info" };
    if (raw.includes("share") || raw === "sent") return { text: "已分享", cls: "pill-success" };
    if (raw.includes("watch") || raw.includes("digest") || raw.includes("done") || raw.includes("cache")) {
      return { text: "已看懂", cls: "pill-info" };
    }
    if (raw.includes("skip")) return { text: "已跳过", cls: "pill-neutral" };
    if (raw.includes("fail") || raw.includes("err")) return { text: "失败待重试", cls: "pill-warning" };
    return { text: "已记录", cls: "pill-neutral" };
  }

  function labelSourceChannel(source) {
    const raw = String(source || "").trim().toLowerCase();
    if (!raw) return "";
    if (raw.includes("fav")) return "收藏夹投喂";
    if (raw.includes("watchlist")) return "待看备忘录";
    if (raw.includes("rcmd")) return "首页推荐";
    if (raw.includes("popular")) return "热门榜";
    if (raw.includes("zone")) return "中文分区";
    if (raw.includes("frequent_up")) return "常看 UP";
    if (raw.includes("search")) return "关键词探索";
    if (raw.includes("reactive") || raw.includes("chat") || raw.includes("qq")) return "聊天发来";
    if (raw.includes("retry")) return "面板重试";
    return raw;
  }

  function labelVerifyStatus(status) {
    const raw = String(status || "pending").trim().toLowerCase();
    if (raw === "visible") return { text: "双视角可见", cls: "pill-success" };
    if (raw === "folded") return { text: "已被折叠", cls: "pill-warning" };
    if (raw === "shadow_hidden") return { text: "仅自己可见（疑似吞评）", cls: "pill-danger" };
    if (raw === "under_review") return { text: "审核中", cls: "pill-warning" };
    if (raw === "target_hidden") return { text: "原评论不可见", cls: "pill-warning" };
    if (raw === "deleted_or_filtered") return { text: "已删除或被拦截", cls: "pill-danger" };
    if (raw === "inconclusive") return { text: "暂未定论", cls: "pill-neutral" };
    return { text: "复核排队中", cls: "pill-info" };
  }

  function formatBiliRemoteState(remoteState) {
    if (remoteState === null || remoteState === undefined || remoteState === "") return "";
    const st = Number(remoteState);
    if (!Number.isFinite(st)) return "";
    if (st === 0) return "正常 (state=0)";
    if (st === 17) return "仅自己可见 (state=17)";
    if (st === 11) return "审核中 (state=11)";
    return `受限态 (state=${Math.trunc(st)})`;
  }

  function resolveCommentInteractBadge(item) {
    const dec = String(item?.decision || "").trim().toLowerCase();
    const vis = String(item?.visibility_status || "").trim().toLowerCase();
    if (dec === "replied" || dec === "reply") {
      if (vis === "visible") {
        return { text: "已回复 · 公开可见", cls: "pill-success", cardCls: "", alertCls: "", alertText: "" };
      }
      if (vis === "folded") {
        return {
          text: "已回复 · 已折叠",
          cls: "pill-warning",
          cardCls: "is-under-review",
          alertCls: "is-warn",
          alertText: "评论目前位于折叠栏中（公开可见，部分新评短暂折叠后可能自动恢复）。",
        };
      }
      if (vis === "shadow_hidden") {
        return {
          text: "已提交 · 仅自己可见",
          cls: "pill-danger",
          cardCls: "is-shadow-hidden",
          alertCls: "is-danger",
          alertText: "该回复被阿瓦隆隐藏（仅自己可见），对方看不到也不会收到通知。",
        };
      }
      if (vis === "under_review") {
        return {
          text: "已提交 · 审核中",
          cls: "pill-warning",
          cardCls: "is-under-review",
          alertCls: "is-warn",
          alertText: "该回复正处于 B 站审核过渡态，可稍后点击「重新核对可见性」确认最终状态。",
        };
      }
      if (vis === "deleted_or_filtered") {
        return {
          text: "已提交 · 已消失/被拦截",
          cls: "pill-danger",
          cardCls: "is-shadow-hidden",
          alertCls: "is-danger",
          alertText: "发评后未在公开与登录视角查到该回复，可能已被删除或拦截。",
        };
      }
      if (vis === "pending") {
        return { text: "已提交 · 复核中", cls: "pill-info", cardCls: "", alertCls: "", alertText: "" };
      }
      if (vis === "inconclusive") {
        return { text: "已提交 · 待确认", cls: "pill-warning", cardCls: "", alertCls: "", alertText: "" };
      }
      return { text: "已回复", cls: "pill-success", cardCls: "", alertCls: "", alertText: "" };
    }
    if (dec === "dry_run" || dec === "dry_run_reply") {
      return { text: "演练命中", cls: "pill-info", cardCls: "", alertCls: "", alertText: "" };
    }
    if (dec === "failed" || dec === "error" || dec === "timeout") {
      return { text: "发送失败", cls: "pill-danger", cardCls: "is-shadow-hidden", alertCls: "", alertText: "" };
    }
    if ((dec === "skip" || dec === "skipped") && vis === "target_hidden") {
      return {
        text: "已跳过 · 原评论不可见",
        cls: "pill-warning",
        cardCls: "is-under-review",
        alertCls: "is-warn",
        alertText: "原评论已删除或仅原作者自己可见（阿瓦隆隐藏），已自动跳过，未消耗看片与回复额度。",
      };
    }
    return { text: "已跳过", cls: "pill-neutral", cardCls: "", alertCls: "", alertText: "" };
  }

  function labelModality(mod) {
    const raw = String(mod || "").toLowerCase();
    if (raw.includes("video")) return "看视频";
    if (raw.includes("vision") || raw.includes("image")) return "看图片";
    if (raw.includes("audio") || raw.includes("speech")) return "听声音";
    if (raw.includes("text")) return "聊文字";
    return "";
  }

  function detectUrlPlatform(text) {
    const s = String(text || "");
    if (/(b23\.tv|bili2233\.cn|bilibili\.com|\bBV[0-9A-Za-z]{10}\b|\bav\d{4,}\b)/i.test(s)) {
      return "bilibili";
    }
    if (/(douyin\.com|iesdouyin\.com|v\.douyin\.com|复制打开抖音|抖音搜索)/i.test(s)) {
      return "douyin";
    }
    return "";
  }

  /* ========================================================================
     2. AstrBot 4.29.4 Bridge SDK & Standalone Mock Fallback
     ======================================================================== */

  const PLUGIN_PREFIX = "astrbot_plugin_video_watch/";
  const ENVELOPE_KEYS = new Set(["status", "message", "data", "code", "reason", "error"]);

  function normalizeEndpoint(endpoint) {
    let ep = String(endpoint || "").trim().replace(/^\/+/, "");
    if (ep.startsWith(PLUGIN_PREFIX)) {
      ep = ep.slice(PLUGIN_PREFIX.length);
    }
    return ep;
  }

  function isResponseEnvelope(val) {
    if (!val || typeof val !== "object" || Array.isArray(val)) return false;
    if (val.status !== "ok" && val.status !== "error") return false;
    if (!Object.prototype.hasOwnProperty.call(val, "data")) return false;
    return Object.keys(val).every((k) => ENVELOPE_KEYS.has(k));
  }

  function extractErrorMessage(err, fallback = "操作未完成，请稍后重试") {
    if (err == null) return fallback;
    if (typeof err === "string") {
      const trimmed = err.trim();
      return trimmed || fallback;
    }
    if (err instanceof Error) {
      const msg = String(err.message || "").trim();
      return msg || fallback;
    }
    if (typeof err === "object") {
      for (const key of ["message", "error", "detail", "reason"]) {
        const val = err[key];
        if (typeof val === "string" && val.trim()) return val.trim();
      }
      if (err.data && typeof err.data === "object") {
        const nested = extractErrorMessage(err.data, "");
        if (nested) return nested;
      }
    }
    try {
      const str = String(err).trim();
      if (str && str !== "[object Object]") return str;
    } catch (_e) {
      // ignore stringify errors
    }
    return fallback;
  }

  function unwrapBridgeResponse(raw) {
    if (isResponseEnvelope(raw)) {
      if (raw.status === "error") {
        throw new Error(extractErrorMessage(raw, "操作未完成，请稍后重试"));
      }
      return raw.data;
    }
    return raw;
  }

  function createStandaloneMockBridge() {
    const demoQrSvg = [
      "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 180 180'>",
      "<rect width='180' height='180' fill='#ffffff'/>",
      "<rect x='16' y='16' width='44' height='44' rx='6' fill='none' stroke='#111827' stroke-width='8'/>",
      "<rect x='28' y='28' width='20' height='20' rx='2' fill='#111827'/>",
      "<rect x='120' y='16' width='44' height='44' rx='6' fill='none' stroke='#111827' stroke-width='8'/>",
      "<rect x='132' y='28' width='20' height='20' rx='2' fill='#111827'/>",
      "<rect x='16' y='120' width='44' height='44' rx='6' fill='none' stroke='#111827' stroke-width='8'/>",
      "<rect x='28' y='132' width='20' height='20' rx='2' fill='#111827'/>",
      "<rect x='76' y='24' width='12' height='12' fill='#111827'/><rect x='94' y='40' width='12' height='12' fill='#111827'/>",
      "<rect x='76' y='76' width='28' height='28' rx='6' fill='#4f46e5'/>",
      "<rect x='24' y='76' width='14' height='14' fill='#111827'/><rect x='46' y='92' width='14' height='14' fill='#111827'/>",
      "<rect x='120' y='78' width='16' height='16' fill='#111827'/><rect x='144' y='98' width='16' height='16' fill='#111827'/>",
      "<rect x='76' y='124' width='14' height='14' fill='#111827'/><rect x='100' y='136' width='16' height='16' fill='#111827'/>",
      "<rect x='132' y='132' width='24' height='24' rx='4' fill='#fe2c55'/>",
      "</svg>",
    ].join("");
    const demoQrUri = `data:image/svg+xml;base64,${btoa(demoQrSvg)}`;

    const mockConfig = {
      reactive: {
        enable: true,
        auto_inject_on_link: true,
        inject_keyframes_to_chat: true,
        max_chat_keyframes: 3,
        request_timeout_s: 45,
        cache_ttl_hours: 24,
        ignore_groups: false,
        inject_recent_browse_memory: true,
      },
      extract: {
        prefer_lowbr: true,
        max_video_bytes_mb: 50,
        max_duration_s: 120,
        analysis_depth: "standard",
        frames_target: 0,
        frame_max_edge: 0,
        max_note_images: 6,
        fetch_comments: true,
        comments_count: 8,
        fetch_bilibili_subtitles: true,
        fetch_bilibili_danmaku: true,
        max_ffmpeg_concurrency: 2,
        download_timeout_s: 90,
        http_timeout_s: 15,
        download_concurrency: 4,
        bilibili_preferred_qn: 32,
      },
      understanding: {
        vision_provider_id: "gemini-flash-vision",
        long_video_provider_id: "",
        long_video_threshold_s: 180,
        fallback_provider_ids: [],
        stt_provider_id: "",
        taste_provider_id: "",
        use_stt_fallback: true,
        try_native_video: true,
        native_video_target_mb: 9.5,
        try_native_audio: true,
        thinking_mode: "inherit",
        max_output_tokens: 4096,
        understanding_timeout_s: 60,
        enable_ad_filter: true,
        enable_scene_keyframes: true,
      },
      browser: {
        enable_browser_fallback: true,
        channel: "msedge",
        headless: false,
        background_window: true,
        cdp_url: "",
        idle_close_seconds: 180,
        max_runs_before_recycle: 15,
        page_timeout_s: 25,
      },
      proactive: {
        auto_browse_enabled: false,
        interval_minutes: 180,
        jitter_minutes: 25,
        browse_platforms: ["douyin", "bilibili"],
        browse_sources: ["hot_search", "feed", "popular"],
        require_douyin_login_for_auto_browse: true,
        bili_zone_names: ["生活", "动物圈", "美食"],
        bili_fav_folder_ids: [],
        enable_bili_rcmd: true,
        enable_frequent_up_follow: true,
        explore_rate: 0.2,
        share_min_score: 7.0,
        max_bili_gets_per_run: 12,
        enable_watch_heartbeat: false,
        enable_bili_comment_at_share: false,
        bili_comment_at_owner_mid: "",
        bili_comment_at_owner_name: "",
        bili_comment_at_min_score: 8.5,
        bili_comment_at_daily_limit: 2,
        bili_comment_verify_enabled: true,
        interests: ["猫咪日常", "独立游戏"],
        max_candidates_per_run: 5,
        daily_share_limit: 5,
        daily_watch_limit: 20,
        dry_run: false,
        qq_share_mode: "message_only",
        bilibili_qq_share_mode: "smart_video_miniapp_link",
        enable_qq_miniapp_card: true,
        qq_video_max_mb: 40,
        qq_video_max_duration_s: 180,
        max_bili_watch_duration_s: 1200,
        qq_message_include_url: true,
        max_shares_per_session: 3,
        multi_share_gap_min_s: 90,
        multi_share_gap_max_s: 360,
        douyin_share_mode: "off",
        douyin_card_fallback_to_link: true,
        douyin_target_friend_name: "",
        douyin_target_user_id: "",
        cross_channel_context_hint: true,
        watchlist_ttl_hours: 72,
        watchlist_nudge_lead_hours: 24,
        watchlist_soft_demote_expired: false,
        pick_provider_id: "",
        share_copy_provider_id: "",
        bili_following_only: false,
        exempt_social_watch_from_limit: true,
        owner_taste_bias_weight: 0.8,
      },
      role_gate: {
        gate_mode: "auto",
        judge_provider_id: "",
        allow_silent_browse: true,
        browse_only_when_shareable: false,
        hard_block_on_sleep_execution: true,
        hard_block_on_foreground_busy: true,
        fail_closed_when_companion_connected: true,
        cache_ttl_minutes: 45,
        min_recheck_minutes: 15,
        max_recheck_minutes: 360,
        worldview_device_gate: false,
        record_watch_to_companion: true,
        daily_activity_cap: 2,
        min_promote_score: 6.5,
        promote_score_soft_mode: false,
      },
      memory: {
        keep_rejected_digests: false,
        enable_embedding_search: false,
        embedding_provider_id: "",
        enable_digest_refresh: false,
        digest_refresh_ttl_hours: 168,
        refresh_candidate_min_age_days: 7,
        enable_topic_digest: false,
        topic_digest_every_n: 20,
        topic_digest_provider_id: "",
        enable_video_archive: false,
        archive_after_days: 180,
        archive_max_importance: 0.6,
      },
      companion: {
        prefer_private_companion: true,
        contact_purpose: "chat",
        target_user_ids: [],
      },
      douyin_dm: {
        watched_conversations: [],
        active_poll_seconds: 4,
        idle_poll_seconds: 18,
        daily_recycle_hour: 4,
        inter_bubble_delay_min_s: 1.2,
        inter_bubble_delay_max_s: 2.8,
        login_timeout_s: 180,
      },
      policy: {
        min_gap_seconds: 30,
        captcha_cooldown_minutes: 120,
        login_wall_cooldown_minutes: 60,
      },
      network: {
        proxy_url: "",
        respect_env_proxy: false,
      },
      decision: {
        provider_id: "",
        enabled_scenes: [...ALL_DECISION_SCENES],
      },
      bilibili_risk: {
        auto_pause_on_risk: true,
        shadow_hidden_pause_threshold: 2,
        write_max_per_minute: 8,
        write_max_per_day: 60,
        local_quiet_hours: "",
      },
      comment_interact: {
        enabled: false,
        poll_interval_minutes: 15,
        handle_at: true,
        handle_reply: true,
        reply_scope: "all",
        owner_mid: "",
        whitelist_mids: [],
        reply_provider_id: "",
        whitelist_bindings: [
          "123456=aiocqhttp:FriendMessage:12000089|小陈|路人阿橘|常一起聊猫咖",
        ],
        daily_reply_limit: 10,
        min_reply_interval_s: 45,
        watch_video_before_reply: true,
        watch_video_timeout_s: 60,
        record_to_companion: true,
        web_search_enabled: false,
        web_search_daily_limit: 10,
        web_search_timeout_s: 8,
        douyin_enabled: false,
        douyin_poll_interval_minutes: 20,
        douyin_reply_scope: "owner_only",
        douyin_owner_id: "",
        douyin_whitelist_ids: [],
        douyin_whitelist_bindings: [],
        douyin_daily_reply_limit: 3,
        douyin_min_reply_interval_s: 180,
      },
    };

    const mockState = {
      douyinLoggedIn: false,
      biliLoggedIn: true,
      dyEnabled: false,
      uiTheme: "",
      pollCount: 0,
      breakers: [],
      biliRisk: {
        emergency_read_only: false,
        emergency_reason: "",
        emergency_triggered_by: "",
        emergency_updated_at: 0,
        account_cooldown_remaining_s: 0,
        account_cooldown_reason: "",
        account_backoff_streak: 0,
        shadow_hidden_streak: 1,
        polling_floors: {
          comment_poll: { floor_s: 60, step: 0, clean_hours: 4.2 },
          dm_poll: { floor_s: 60, step: 0, clean_hours: 6.0 },
        },
        write_budget: {
          minute_used: 1,
          day_used: 9,
        },
        active_cooldowns: [],
        recent_top_endpoints: [
          { method: "GET", path: "/x/v2/reply/reply", count: 14 },
          { method: "GET", path: "/x/msgfeed/at", count: 9 },
          { method: "GET", path: "/x/web-interface/view", count: 6 },
          { method: "POST", path: "/x/v2/reply/add", count: 3 },
        ],
        last_alert: {
          kind: "",
          message: "",
          at: 0,
        },
      },
      lastRoleDecision: null,
      nextWatchlistId: 3,
      watchlist: [
        {
          id: 1,
          platform: "bilibili",
          media_key: "bilibili:BV1demo202",
          target_ref: "https://www.bilibili.com/video/BV1demo202",
          title_hint: "【示例】冬日烤红薯与热可可的治愈厨房",
          note: "下班回家看这个超下饭",
          recommender: "QQ 聊天推荐",
          state: "pending",
          created_at: Math.floor(Date.now() / 1000) - 3200,
          expires_at: Math.floor(Date.now() / 1000) + 250000,
        },
        {
          id: 2,
          platform: "bilibili",
          media_key: "",
          target_ref: "独立游戏幕后开发纪录片",
          title_hint: "",
          note: "有空可以搜一搜这类主题",
          recommender: "面板添加",
          state: "pending",
          created_at: Math.floor(Date.now() / 1000) - 18000,
          expires_at: Math.floor(Date.now() / 1000) + 240000,
        },
      ],
      taste: {
        days: 7,
        total_count: 11,
        scored_count: 11,
        avg_score: 7.4,
        zones: [
          { tname: "动物圈", count: 4, scored_count: 4, avg_score: 8.6 },
          { tname: "美食", count: 3, scored_count: 3, avg_score: 7.9 },
          { tname: "科技", count: 2, scored_count: 2, avg_score: 6.5 },
          { tname: "娱乐", count: 2, scored_count: 2, avg_score: 4.1 },
        ],
        liked: ["动物圈", "美食"],
        disliked: ["娱乐"],
        affinity_counts: { love: 2, like: 1, neutral: 1, dislike: 0 },
        persona_aligned_count: 4,
        active_persona_taste: {
          persona_name: "演示角色",
          profile_text: "偏爱治愈系猫咪日常、手作料理与节奏舒服的独立游戏幕后，对生硬带货与引战吐槽不太感冒。",
          source: "companion",
        },
        summary_text: "近7天看过11条（均分7.4）；偏爱：动物圈(8.6分/4条)、美食(7.9分/3条)；兴致偏低：娱乐(4.1分/2条)",
        recent_items: [
          { media_key: "bilibili:BV1demo001", platform: "bilibili", tname: "动物圈", up_mid: "10086", up_name: "演示猫咖日记", title: "雨夜猫咖的橘猫偷喝拿铁全过程", self_score: 8.8, persona_affinity: "love", taste_reason: "橘猫擦嘴的反差动作太治愈，节奏轻快", source_tag: "rcmd", watched_at: Math.floor(Date.now() / 1000) - 1800 },
          { media_key: "douyin:739000000001", platform: "douyin", tname: "美食", up_mid: "20086", up_name: "演示美食家", title: "三分钟学会超嫩滑蛋牛肉饭", self_score: 8.1, persona_affinity: "like", taste_reason: "步骤很清楚不废话，看饿了", source_tag: "feed", watched_at: Math.floor(Date.now() / 1000) - 7200 },
          { media_key: "bilibili:BV1demo009", platform: "bilibili", tname: "科技", up_mid: "30086", up_name: "演示极客室", title: "十年前的老掌机还能跑什么", self_score: 6.6, persona_affinity: "neutral", taste_reason: "怀旧科普不错但中段偏长", source_tag: "zone", watched_at: Math.floor(Date.now() / 1000) - 21600 },
        ],
        recent_watches: [
          { media_key: "bilibili:BV1demo001", platform: "bilibili", tname: "动物圈", up_mid: "10086", up_name: "演示猫咖日记", title: "雨夜猫咖的橘猫偷喝拿铁全过程", self_score: 8.8, persona_affinity: "love", taste_reason: "橘猫擦嘴的反差动作太治愈，节奏轻快", source_tag: "rcmd", watched_at: Math.floor(Date.now() / 1000) - 1800 },
          { media_key: "douyin:739000000001", platform: "douyin", tname: "美食", up_mid: "20086", up_name: "演示美食家", title: "三分钟学会超嫩滑蛋牛肉饭", self_score: 8.1, persona_affinity: "like", taste_reason: "步骤很清楚不废话，看饿了", source_tag: "feed", watched_at: Math.floor(Date.now() / 1000) - 7200 },
          { media_key: "bilibili:BV1demo009", platform: "bilibili", tname: "科技", up_mid: "30086", up_name: "演示极客室", title: "十年前的老掌机还能跑什么", self_score: 6.6, persona_affinity: "neutral", taste_reason: "怀旧科普不错但中段偏长", source_tag: "zone", watched_at: Math.floor(Date.now() / 1000) - 21600 },
        ],
        recent_reasons: [
          "橘猫擦嘴的反差动作太治愈，节奏轻快",
          "步骤很清楚不废话，看饿了",
        ],
        skipped_ups: [
          { up_mid: "990011", up_name: "演示营销号A", count: 3, avg_score: 3.4, last_watched_at: Math.floor(Date.now() / 1000) - 432000, skip_until: Math.floor(Date.now() / 1000) + 2160000, remaining_days: 25.0 },
        ],
      },
      interestProfile: {
        interests: [
          { topic: "治愈系猫咪日常", source: "manual", evidence: "闲暇最爱看软萌小动物" },
          { topic: "独立游戏幕后", source: "persona_draft", evidence: "人设喜欢细品小众作品与创作过程" },
        ],
        dislikes: [
          { topic: "硬广带货", source: "manual", evidence: "影响观看体验" },
        ],
        explore_seeds: [
          { topic: "胶片摄影", source: "persona_draft", evidence: "偶尔想尝试缓慢安静的影像风格" },
        ],
        persona_name: "演示角色",
        updated_at: Math.floor(Date.now() / 1000) - 3600,
      },
      commentVerifications: [
        {
          rpid: 200001,
          oid: 10001,
          reply_type: 1,
          bvid: "BV1demo001",
          owner_mid: "123456",
          at_verified: true,
          status: "visible",
          checkpoint1_status: "visible",
          checkpoint2_status: "",
          anon_found: true,
          auth_found: false,
          note: "35s 游客视角已确认公开可见",
          created_at: Math.floor(Date.now() / 1000) - 2400,
          updated_at: Math.floor(Date.now() / 1000) - 2365,
        },
      ],
      commentInteractions: [
        {
          rpid: 200001,
          platform: "bilibili",
          feed_kind: "at",
          oid: "10001",
          bvid: "BV1demo001",
          reply_type: 1,
          root_rpid: 200001,
          posted_rpid: 900101,
          sender_mid: "123456",
          sender_name: "路人阿橘",
          incoming_text: "@演示B站小号 哈哈这只橘猫偷喝奶泡是不是像你上次说的那只",
          reply_text: "对！！而且它还一脸淡定地擦了擦嘴，太会装无辜了哈哈",
          decision: "reply",
          reason: "友好日常互动",
          visibility_status: "visible",
          remote_state: 0,
          visibility_checked_at: Math.floor(Date.now() / 1000) - 2340,
          visibility_detail: "登录态 state=0，游客视角已确认公开可见",
          companion_umo: "aiocqhttp:FriendMessage:12000089",
          bound_user_label: "小陈",
          provider_used: "gpt-4o-mini-chat",
          created_at: Math.floor(Date.now() / 1000) - 2400,
        },
        {
          rpid: 200003,
          platform: "bilibili",
          feed_kind: "reply",
          oid: "10003",
          bvid: "BV1demo003",
          reply_type: 1,
          root_rpid: 200003,
          posted_rpid: 900103,
          sender_mid: "123456",
          sender_name: "熟人小陈",
          incoming_text: "这个转场剪辑太丝滑了吧，你也来看看！",
          reply_text: "刚看完！第二段无缝切镜真的惊艳，节奏踩得超准",
          decision: "reply",
          reason: "友好日常互动",
          visibility_status: "shadow_hidden",
          remote_state: 17,
          visibility_checked_at: Math.floor(Date.now() / 1000) - 1150,
          visibility_detail: "登录态读到 state=17（仅自己可见），游客视角未见该回复",
          companion_umo: "aiocqhttp:FriendMessage:12000089",
          bound_user_label: "小陈",
          provider_used: "gpt-4o-mini-chat",
          created_at: Math.floor(Date.now() / 1000) - 1200,
        },
        {
          rpid: 200004,
          platform: "bilibili",
          feed_kind: "at",
          oid: "10004",
          bvid: "BV1demo004",
          reply_type: 1,
          root_rpid: 200004,
          posted_rpid: 900104,
          sender_mid: "223344",
          sender_name: "路人小青",
          incoming_text: "@演示B站小号 晚安电台这首配乐叫什么名字呀",
          reply_text: "听起来像是原声吉他改编版，氛围特别治愈",
          decision: "reply",
          reason: "友好日常互动",
          visibility_status: "under_review",
          remote_state: 11,
          visibility_checked_at: Math.floor(Date.now() / 1000) - 300,
          visibility_detail: "服务端返回 state=11（审核过渡态），可点击重新核对确认最终结果",
          companion_umo: "",
          bound_user_label: "",
          provider_used: "gpt-4o-mini-chat",
          created_at: Math.floor(Date.now() / 1000) - 360,
        },
        {
          rpid: 200005,
          platform: "bilibili",
          feed_kind: "at",
          oid: "10005",
          bvid: "BV1demo005",
          reply_type: 1,
          root_rpid: 200005,
          posted_rpid: 0,
          sender_mid: "123456",
          sender_name: "熟人小陈",
          incoming_text: "@演示B站小号 来看看这条评论区",
          reply_text: "",
          decision: "skip",
          reason: "原评论已被阿瓦隆隐藏或删除（code=12006 / state=17），跳过未回复",
          visibility_status: "target_hidden",
          remote_state: 17,
          visibility_checked_at: Math.floor(Date.now() / 1000) - 4200,
          visibility_detail: "发前预检命中 code=12006，未消耗看片与回复额度",
          companion_umo: "",
          bound_user_label: "小陈",
          provider_used: "",
          created_at: Math.floor(Date.now() / 1000) - 4200,
        },
        {
          rpid: 200002,
          platform: "bilibili",
          feed_kind: "reply",
          oid: "10002",
          bvid: "BV1demo009",
          reply_type: 1,
          root_rpid: 200002,
          posted_rpid: 0,
          sender_mid: "654321",
          sender_name: "演示广告号",
          incoming_text: "点击主页链接免费领取福利课程",
          reply_text: "",
          decision: "skipped",
          reason: "疑似推广引流信息",
          visibility_status: "",
          remote_state: null,
          visibility_checked_at: 0,
          visibility_detail: "",
          companion_umo: "",
          bound_user_label: "",
          provider_used: "",
          created_at: Math.floor(Date.now() / 1000) - 9600,
        },
      ],
      history: [
        {
          media_key: "bilibili:BV1demo001",
          platform: "bilibili",
          media_id: "BV1demo001",
          title: "【示例】雨夜猫咖的橘猫偷喝拿铁全过程",
          author: "演示UP主",
          duration_s: 142,
          summary: "视频记录了雨夜咖啡馆里一只胖橘趁店员转身，悄悄把爪子伸进奶泡杯里舔了一口并被抓包的可爱瞬间，弹幕都在刷“它甚至还擦了擦嘴”。",
          self_score: 8.8,
          taste_reason: "橘猫擦嘴的反差动作太治愈，节奏轻快",
          importance: 1.13,
          pinned: true,
          share_count: 1,
          digest_version: 2,
          state: "watched_silent",
          mode_used: "native_video_stream",
          share_url: "https://www.bilibili.com/video/BV1demo001",
          updated_at: Date.now() - 18 * 60 * 1000,
        },
        {
          media_key: "douyin:739000000001",
          platform: "douyin",
          media_id: "739000000001",
          title: "【示例】三分钟学会超嫩滑蛋牛肉饭",
          author: "演示美食家",
          duration_s: 185,
          summary: "主打用低温滑炒和淀粉水勾薄芡保持牛肉嫩度，最后淋上蛋液余温焖 20 秒，热评第一吐槽“我做完只收获了一盘蛋炒黑炭”。",
          self_score: 8.1,
          taste_reason: "步骤清晰不废话，看饿了",
          importance: 0.96,
          pinned: false,
          share_count: 1,
          digest_version: 1,
          state: "shared",
          mode_used: "keyframes_audio",
          share_url: "https://www.douyin.com/video/739000000001",
          updated_at: Date.now() - 95 * 60 * 1000,
        },
      ],
      topics: [
        {
          topic: "治愈日常与美食",
          media_keys: ["bilibili:BV1demo001", "douyin:739000000001"],
          source_count: 2,
          summary: "近期看过的治愈猫咖与快手料理视频都偏向温暖慢节奏、强画面质感与轻松吐槽弹幕，适合作为晚间轻松聊天话题。",
          bullets: [
            "[视频1] 雨夜猫咖胖橘偷喝拿铁后淡定擦嘴，治愈度高、弹幕反差感强",
            "[视频2] 低温滑炒 + 余温焖蛋是嫩牛肉饭关键，热评自嘲梗很适合互动",
          ],
          updated_at: Math.floor(Date.now() / 1000) - 3600,
        },
      ],
      refreshCandidates: [
        {
          media_key: "bilibili:BV1demo009",
          platform: "bilibili",
          media_id: "BV1demo009",
          title: "【示例】十年前的老掌机还能跑什么",
          author_name: "演示极客室",
          mode_used: "metadata_only",
          confidence: "low",
          digest_version: 1,
          created_at: Math.floor(Date.now() / 1000) - 10 * 86400,
          updated_at: Math.floor(Date.now() / 1000) - 10 * 86400,
        },
      ],
      rejectedVideos: [],
      gateAudit: [
        {
          id: 1,
          media_key: "bilibili:BV1ad00001",
          gate: "store_write",
          decision: "rejected",
          reason: "is_pure_ad",
          created_at: Math.floor(Date.now() / 1000) - 7200,
        },
      ],
      archivedCount: 0,
      roomAccessGrants: {},
    };

    function mergeDeep(target, patch) {
      if (!patch || typeof patch !== "object") return;
      for (const [k, v] of Object.entries(patch)) {
        if (v && typeof v === "object" && !Array.isArray(v) && target[k] && typeof target[k] === "object") {
          mergeDeep(target[k], v);
        } else {
          target[k] = v;
        }
      }
    }

    const mockCompanionTargets = [
      {
        id: "12000089",
        id_masked: "12***89",
        umo: "aiocqhttp:FriendMessage:12000089",
        umo_masked: "ai***89",
        label: "小陈 · QQ私聊",
        display_name: "小陈",
        call_name: "小陈",
        role_name: "演示角色",
        platform: "aiocqhttp",
        is_core: true,
        proactive_authorized: true,
        auth_status: "authorized",
      },
      {
        id: "23000045",
        id_masked: "23***45",
        umo: "aiocqhttp:FriendMessage:23000045",
        umo_masked: "ai***45",
        label: "阿明 · QQ私聊",
        display_name: "阿明",
        call_name: "阿明",
        role_name: "演示角色",
        platform: "aiocqhttp",
        is_core: false,
        proactive_authorized: true,
        auth_status: "authorized",
      },
      {
        id: "27000022",
        id_masked: "27***22",
        umo: "aiocqhttp:FriendMessage:27000022",
        umo_masked: "ai***22",
        label: "访客小号 · QQ私聊",
        display_name: "访客小号",
        call_name: "访客小号",
        role_name: "演示角色",
        platform: "aiocqhttp",
        is_core: false,
        proactive_authorized: false,
        auth_status: "proactive_denied",
        note: "未授权主动联系",
      },
    ];

    function buildMockCompanionShareSummary() {
      const preferPc = mockConfig.companion.prefer_private_companion !== false;
      const configured = normalizeCompanionTargetIdList(mockConfig.companion.target_user_ids);
      if (!preferPc) {
        return {
          prefer_private_companion: false,
          companion_connected: true,
          mode: "standalone_only",
          status_reason: "standalone_only",
          configured_ids: configured,
          effective_targets: [],
          invalid_configured_targets: [],
        };
      }
      const mode = configured.length === 0 ? "auto_authorized" : "explicit";
      const invalid = [];
      let effective = [];
      if (mode === "auto_authorized") {
        effective = mockCompanionTargets.filter((t) => t.proactive_authorized !== false);
      } else {
        for (const cid of configured) {
          const hit = mockCompanionTargets.find((t) => t.id === cid || t.umo === cid);
          if (!hit) {
            invalid.push({
              id: cid,
              id_masked: maskIdentifierClient(cid),
              label: maskIdentifierClient(cid),
              reason: "not_in_candidates",
            });
          } else if (hit.proactive_authorized === false) {
            invalid.push({
              id: cid,
              id_masked: hit.id_masked || maskIdentifierClient(cid),
              label: hit.display_name || hit.label || hit.id_masked,
              reason: "proactive_denied",
            });
          } else {
            effective.push(hit);
          }
        }
      }
      return {
        prefer_private_companion: true,
        companion_connected: true,
        mode,
        status_reason: effective.length > 0 ? "ok" : "no_authorized_target",
        configured_ids: configured,
        effective_targets: deepClone(effective),
        invalid_configured_targets: invalid,
      };
    }

    function parseMockBindingEntry(raw) {
      if (raw && typeof raw === "object" && !Array.isArray(raw)) {
        const mid = normalizeBiliMidClient(raw.bili_mid || raw.mid || "");
        const umo = String(raw.companion_umo || raw.target || "").trim();
        const uid = String(raw.companion_user_id || raw.user_id || "").trim();
        const target = umo || uid;
        if (!mid) throw new Error("请填写有效的 B 站数字 UID 或个人空间链接");
        if (!target) throw new Error("请选择对应的陪伴私聊对象");
        return {
          bili_mid: mid,
          companion_umo: umo.includes(":") ? umo : (target.includes(":") ? target : ""),
          companion_user_id: uid || (target.includes(":") ? target.split(":").pop() : target),
          user_label: String(raw.user_label || raw.label || "").trim(),
          bili_name: String(raw.bili_name || "").trim(),
          note: String(raw.note || "").trim(),
        };
      }
      const line = String(raw || "").trim();
      if (!line || !line.includes("=")) throw new Error("绑定格式不正确");
      const eqIdx = line.indexOf("=");
      const mid = normalizeBiliMidClient(line.slice(0, eqIdx));
      if (!mid) throw new Error("请填写有效的 B 站数字 UID 或个人空间链接");
      const parts = line.slice(eqIdx + 1).split("|").map((s) => s.trim());
      const target = parts[0] || "";
      if (!target) throw new Error("请选择对应的陪伴私聊对象");
      return {
        bili_mid: mid,
        companion_umo: target.includes(":") ? target : "",
        companion_user_id: target.includes(":") ? target.split(":").pop() : target,
        user_label: parts[1] || "",
        bili_name: parts[2] || "",
        note: parts[3] || "",
      };
    }

    function formatMockBindingString(b) {
      const target = b.companion_umo || b.companion_user_id;
      const tail = [b.user_label || "", b.bili_name || "", b.note || ""];
      while (tail.length > 0 && !tail[tail.length - 1]) tail.pop();
      return tail.length > 0 ? `${b.bili_mid}=${target}|${tail.join("|")}` : `${b.bili_mid}=${target}`;
    }

    function buildMockEnrichedBindings() {
      const replySlot = String(mockConfig.comment_interact.reply_provider_id || "").trim();
      const defProvId = replySlot || "gemini-flash-vision";
      const defProvName = defProvId === "gemini-flash-vision"
        ? "gemini-2.5-flash"
        : (defProvId === "gpt-4o-mini-chat" ? "gpt-4o-mini" : defProvId);
      const out = [];
      for (const raw of mockConfig.comment_interact.whitelist_bindings || []) {
        let b;
        try {
          b = parseMockBindingEntry(raw);
        } catch (_err) {
          continue;
        }
        const matched = mockCompanionTargets.find(
          (t) => (b.companion_umo && t.umo === b.companion_umo) || (b.companion_user_id && t.id === b.companion_user_id)
        );
        out.push({
          bili_mid: b.bili_mid,
          companion_user_id: b.companion_user_id || matched?.id || "",
          companion_umo: b.companion_umo || matched?.umo || "",
          user_label: b.user_label,
          bili_name: b.bili_name,
          note: b.note,
          resolved_label: b.user_label || matched?.call_name || matched?.display_name || matched?.label || b.companion_user_id,
          resolved_role: matched?.role_name || "",
          resolved_provider_id: defProvId,
          resolved_provider_name: defProvName,
        });
      }
      return out;
    }

    function buildStatus() {
      const accountReady = mockState.douyinLoggedIn || mockState.biliLoggedIn;
      const friendReady = true;
      const pendingCount = mockState.watchlist.filter((item) => item.state === "pending").length;
      const effectiveSttId = mockConfig.understanding.stt_provider_id || "whisper_default";
      const configuredEmbId = String(mockConfig.memory.embedding_provider_id || "").trim();
      const effectiveEmbId = configuredEmbId || "openai-emb-small";
      const effectiveEmbLabel = effectiveEmbId === "bge-m3-local"
        ? "bge-m3"
        : (effectiveEmbId === "openai-emb-small" ? "text-embedding-3-small" : effectiveEmbId);
      return {
        plugin_version: "1.5.5",
        ui: {
          theme: mockState.uiTheme,
        },
        stt_available: true,
        stt_provider_id: effectiveSttId,
        watchlist_pending_count: pendingCount,
        memory: {
          fts5_enabled: true,
          topic_count: mockState.topics.length,
          archived_count: mockState.archivedCount,
          rejected_count: mockState.rejectedVideos.length,
          pinned_count: mockState.history.filter((x) => x.pinned).length,
          refresh_candidate_count: mockState.refreshCandidates.length,
          keep_rejected_digests: Boolean(mockConfig.memory.keep_rejected_digests),
          enable_embedding_search: Boolean(mockConfig.memory.enable_embedding_search),
          embedding_available: true,
          embedding_provider_id: configuredEmbId,
          effective_embedding_provider_id: effectiveEmbId,
          embedding_provider_label: effectiveEmbLabel,
          enable_digest_refresh: Boolean(mockConfig.memory.enable_digest_refresh),
          enable_topic_digest: Boolean(mockConfig.memory.enable_topic_digest),
          enable_video_archive: Boolean(mockConfig.memory.enable_video_archive),
        },
        accounts: {
          douyin: {
            logged_in: mockState.douyinLoggedIn,
            verified: Boolean(mockState.douyinLoggedIn),
            nickname: mockState.douyinLoggedIn ? "演示抖音小号" : "",
            uid: mockState.douyinLoggedIn ? "demo_dy_01" : "",
            avatar: "",
            status_text: mockState.douyinLoggedIn ? "已在线核验（账号在线，可用于刷抖音与私信）" : "未登录（免登录也可直接看链接）",
            captcha_tripped: false,
            effective_headless: Boolean(mockConfig.browser?.headless),
            cdp_mode: Boolean(String(mockConfig.browser?.cdp_url || "").trim()),
            cdp_connected: false,
            captcha_remaining_s: 0,
            http_watch_available: true,
          },
          bilibili: {
            logged_in: mockState.biliLoggedIn,
            nickname: mockState.biliLoggedIn ? "演示B站小号" : "",
            uid: mockState.biliLoggedIn ? "88001234" : "",
            avatar: "",
            level: mockState.biliLoggedIn ? 5 : 0,
            status_text: mockState.biliLoggedIn ? "已登录 · 用于高清视频 / AI 字幕 / 热门刷片与防风控（分享均在 QQ 进行）" : "未登录，扫码可解锁高清视频、AI 字幕与防风控",
            need_refresh: false,
            auto_refresh_supported: true,
            has_refresh_token: mockState.biliLoggedIn,
            auto_refresh_ready: mockState.biliLoggedIn,
            last_refreshed_at: mockState.biliLoggedIn ? Math.floor(Date.now() / 1000) - 86400 : 0,
            auto_refresh_status: mockState.biliLoggedIn ? "ready" : "logged_out",
            auto_refresh_label: mockState.biliLoggedIn ? "自动续期正常" : "扫码登录后自动开启",
          },
        },
        platforms: {
          douyin: { exists: mockState.dyEnabled, id: "douyin_main", enabled: mockState.dyEnabled, running: mockState.dyEnabled && mockState.douyinLoggedIn, label: "抖音私信" },
        },
        companion: { detected: true, version: "7.5.9", paired_count: 1, path_1a_ready: true },
        role_gate: {
          gate_mode: mockConfig.role_gate.gate_mode,
          judge_provider_id: mockConfig.role_gate.judge_provider_id,
          allow_silent_browse: mockConfig.role_gate.allow_silent_browse && !mockConfig.role_gate.browse_only_when_shareable,
          fail_closed: mockConfig.role_gate.fail_closed_when_companion_connected,
          record_watch_to_companion: mockConfig.role_gate.record_watch_to_companion,
          daily_activity_cap: mockConfig.role_gate.daily_activity_cap,
          consecutive_errors: 0,
          cache_active: false,
          cache_remaining_s: 0,
          last_decision: mockState.lastRoleDecision,
        },
        comment_interact: {
          enabled: Boolean(mockConfig.comment_interact.enabled),
          running: Boolean(mockConfig.comment_interact.enabled && mockState.biliLoggedIn),
          reply_scope: mockConfig.comment_interact.reply_scope,
          daily_reply_limit: mockConfig.comment_interact.daily_reply_limit,
          today_replies: mockState.commentInteractions.filter((x) => x.decision === "replied" || x.decision === "reply").length,
          handle_at: mockConfig.comment_interact.handle_at,
          handle_reply: mockConfig.comment_interact.handle_reply,
        },
        bili_risk: {
          emergency_read_only: Boolean(mockState.biliRisk.emergency_read_only),
          emergency_reason: String(mockState.biliRisk.emergency_reason || ""),
          emergency_triggered_by: String(mockState.biliRisk.emergency_triggered_by || ""),
          emergency_updated_at: Number(mockState.biliRisk.emergency_updated_at || 0),
          account_cooldown_remaining_s: Number(mockState.biliRisk.account_cooldown_remaining_s || 0),
          account_cooldown_reason: String(mockState.biliRisk.account_cooldown_reason || ""),
          account_backoff_streak: Number(mockState.biliRisk.account_backoff_streak || 0),
          shadow_hidden_streak: Number(mockState.biliRisk.shadow_hidden_streak || 0),
          shadow_hidden_threshold: Number(mockConfig.bilibili_risk?.shadow_hidden_pause_threshold ?? 2),
          auto_pause_on_risk: mockConfig.bilibili_risk?.auto_pause_on_risk !== false,
          local_quiet_hours: String(mockConfig.bilibili_risk?.local_quiet_hours || ""),
          in_local_quiet_hours: false,
          polling_floors: deepClone(mockState.biliRisk.polling_floors),
          write_budget: {
            minute_used: Number(mockState.biliRisk.write_budget.minute_used || 0),
            minute_limit: Number(mockConfig.bilibili_risk?.write_max_per_minute ?? 8),
            day_used: Number(mockState.biliRisk.write_budget.day_used || 0),
            day_limit: Number(mockConfig.bilibili_risk?.write_max_per_day ?? 60),
          },
          active_cooldowns: deepClone(mockState.biliRisk.active_cooldowns),
          recent_top_endpoints: deepClone(mockState.biliRisk.recent_top_endpoints),
          last_alert: deepClone(mockState.biliRisk.last_alert),
        },
        model: {
          vision_provider_id: mockConfig.understanding.vision_provider_id,
          active_provider_id: "gemini-flash-vision",
          understanding_timeout_s: mockConfig.understanding.understanding_timeout_s,
          stt_available: true,
          stt_provider_id: effectiveSttId,
          configured_stt_provider_id: mockConfig.understanding.stt_provider_id || "",
          active_stt_provider_id: "whisper_default",
          stt_provider_label: effectiveSttId === "whisper_default" ? "whisper-1" : effectiveSttId,
          stt_provider_count: 1,
          use_stt_fallback: mockConfig.understanding.use_stt_fallback !== false,
          enable_ad_filter: mockConfig.understanding.enable_ad_filter !== false,
          enable_scene_keyframes: mockConfig.understanding.enable_scene_keyframes !== false,
          decision_supported: true,
          decision_available: true,
          decision_provider_id: isDecisionDisabledValue(mockConfig.decision.provider_id)
            ? ""
            : (String(mockConfig.decision.provider_id || "").trim() || "gemini_decision"),
          decision_provider_label: isDecisionDisabledValue(mockConfig.decision.provider_id)
            ? ""
            : (String(mockConfig.decision.provider_id || "").trim() === "system_one_fast"
              ? "system_one_decision/system_one_fast"
              : "gemini_decision/gemini-decision-2"),
          decision_supports_multimodal: !isDecisionDisabledValue(mockConfig.decision.provider_id)
            && String(mockConfig.decision.provider_id || "").trim() !== "system_one_fast",
        },
        usage: {
          date: new Date().toISOString().slice(0, 10),
          watches: 3,
          shares: 1,
          daily_watch_limit: mockConfig.proactive.daily_watch_limit,
          daily_share_limit: mockConfig.proactive.daily_share_limit,
          tokens_est: 18400,
        },
        breakers: mockState.breakers,
        checklist: {
          account_ready: accountReady,
          model_ready: true,
          friend_ready: friendReady,
          dm_ready: mockState.dyEnabled,
          share_ready: true,
        },
        config_summary: {
          qq_share_mode: mockConfig.proactive.qq_share_mode,
          bilibili_qq_share_mode: mockConfig.proactive.bilibili_qq_share_mode,
          enable_qq_miniapp_card: mockConfig.proactive.enable_qq_miniapp_card,
          douyin_share_mode: mockConfig.proactive.douyin_share_mode,
          auto_browse_enabled: mockConfig.proactive.auto_browse_enabled,
          bili_zone_names: deepClone(mockConfig.proactive.bili_zone_names || []),
          enable_bili_rcmd: mockConfig.proactive.enable_bili_rcmd !== false,
          enable_frequent_up_follow: mockConfig.proactive.enable_frequent_up_follow !== false,
          explore_rate: mockConfig.proactive.explore_rate ?? 0.2,
          share_min_score: mockConfig.proactive.share_min_score ?? 7.0,
          enable_watch_heartbeat: Boolean(mockConfig.proactive.enable_watch_heartbeat),
        },
      };
    }

    return {
      isStandalone: true,
      async ready() {
        return { pluginName: "astrbot_plugin_video_watch", isDark: false };
      },
      getContext() {
        return { pluginName: "astrbot_plugin_video_watch", isDark: document.documentElement.getAttribute("data-theme") === "dark" };
      },
      async apiGet(ep, params = {}) {
        const clean = normalizeEndpoint(ep);
        await new Promise((r) => setTimeout(r, 120));
        if (clean === "status") return buildStatus();
        if (clean === "providers") {
          const mockDecisionProviders = [
            {
              id: "gemini_decision",
              model: "gemini-decision-2",
              type: "gemini_decision",
              provider_type: "decision",
              display_label: "gemini_decision/gemini-decision-2",
              is_active: true,
              supports_multimodal: true,
              is_fast: true,
            },
            {
              id: "system_one_fast",
              model: "jev-latest",
              type: "system_one_decision",
              provider_type: "decision",
              display_label: "system_one_decision/system_one_fast",
              is_active: false,
              supports_multimodal: false,
              is_fast: true,
            },
          ];
          const cfgDec = String(mockConfig.decision?.provider_id || "").trim();
          const effDec = isDecisionDisabledValue(cfgDec)
            ? ""
            : (cfgDec || "gemini_decision");
          const effDecObj = mockDecisionProviders.find((d) => d.id === effDec) || null;
          return {
            chat_providers: [
              { id: "gemini-flash-vision", model: "gemini-2.5-flash", type: "google", modalities: ["text", "image", "video", "audio"], is_active: true, recommended: true },
              { id: "gpt-4o-mini-chat", model: "gpt-4o-mini", type: "openai", modalities: ["text", "image"], is_active: false, recommended: true },
              { id: "deepseek-chat-only", model: "deepseek-chat", type: "openai", modalities: ["text"], is_active: false, recommended: false },
            ],
            stt_providers: [
              { id: "whisper_default", model: "whisper-1", type: "openai_stt", is_active: true },
            ],
            embedding_providers: [
              { id: "openai-emb-small", model: "text-embedding-3-small", type: "openai_embedding", dim: 1536, is_active: true },
              { id: "bge-m3-local", model: "bge-m3", type: "openai_embedding", dim: 1024, is_active: false },
            ],
            decision_supported: true,
            decision_providers: mockDecisionProviders,
            active_decision_provider_id: "gemini_decision",
            configured_decision_provider_id: cfgDec,
            effective_decision_provider_id: effDec,
            effective_decision_supports_multimodal: Boolean(effDecObj?.supports_multimodal),
            active_stt_provider_id: "whisper_default",
            active_embedding_provider_id: "openai-emb-small",
            effective_embedding_provider_id: String(mockConfig.memory.embedding_provider_id || "").trim() || "openai-emb-small",
            active_chat_provider_id: "gemini-flash-vision",
            active_chat_provider_name: "gemini-2.5-flash",
          };
        }
        if (clean === "watchlist") {
          const stFilter = params?.state || "pending";
          const items = stFilter === "all"
            ? deepClone(mockState.watchlist)
            : deepClone(mockState.watchlist.filter((item) => item.state === stFilter));
          const pendingCount = mockState.watchlist.filter((item) => item.state === "pending").length;
          return { items, pending_count: pendingCount, state: stFilter };
        }
        if (clean === "taste") {
          return deepClone(mockState.taste);
        }
        if (clean === "taste/profile") {
          const p = deepClone(mockState.interestProfile);
          const summaryParts = [];
          if (p.interests.length) summaryParts.push(`偏爱：${p.interests.map((x) => x.topic).join("、")}`);
          if (p.dislikes.length) summaryParts.push(`少看：${p.dislikes.map((x) => x.topic).join("、")}`);
          if (p.explore_seeds.length) summaryParts.push(`探索种子：${p.explore_seeds.map((x) => x.topic).join("、")}`);
          return {
            profile: p,
            prompt_preview: summaryParts.join("；"),
            active_persona_taste: deepClone(mockState.taste.active_persona_taste),
          };
        }
        if (clean === "comment-interact/status") {
          const repliedToday = mockState.commentInteractions.filter((x) => x.decision === "replied" || x.decision === "reply").length;
          const replySlot = String(mockConfig.comment_interact.reply_provider_id || "").trim();
          const effProvId = replySlot || "gemini-flash-vision";
          const effProvName = effProvId === "gemini-flash-vision"
            ? "gemini-2.5-flash"
            : (effProvId === "gpt-4o-mini-chat" ? "gpt-4o-mini" : effProvId);
          return {
            status: {
              enabled: Boolean(mockConfig.comment_interact.enabled),
              running: Boolean(mockConfig.comment_interact.enabled && mockState.biliLoggedIn),
              poll_interval_minutes: mockConfig.comment_interact.poll_interval_minutes,
              handle_at: mockConfig.comment_interact.handle_at,
              handle_reply: mockConfig.comment_interact.handle_reply,
              reply_scope: mockConfig.comment_interact.reply_scope,
              reply_provider_id: replySlot,
              daily_reply_limit: mockConfig.comment_interact.daily_reply_limit,
              today_replies: repliedToday,
            },
            interactions: deepClone(mockState.commentInteractions),
            recent_verifications: deepClone(mockState.commentVerifications),
            today_replies: repliedToday,
            daily_reply_limit: mockConfig.comment_interact.daily_reply_limit,
            bindings: buildMockEnrichedBindings(),
            companion_targets: deepClone(mockCompanionTargets),
            resolved_default_provider: {
              provider_id: effProvId,
              provider_name: effProvName,
              source: replySlot ? "explicit" : "active_chat",
            },
            douyin: {
              enabled: Boolean(mockConfig.comment_interact.douyin_enabled),
              running: Boolean(mockConfig.comment_interact.douyin_enabled && mockState.douyinLoggedIn),
              reply_scope: mockConfig.comment_interact.douyin_reply_scope || "owner_only",
              owner_id: mockConfig.comment_interact.douyin_owner_id || "",
              daily_reply_limit: mockConfig.comment_interact.douyin_daily_reply_limit,
              today_replies: 0,
              recent_interactions: [],
            },
          };
        }
        if (clean === "config") return deepClone(mockConfig);
        if (clean === "friends") {
          const platReq = String(params?.platform || "all").toLowerCase();
          return {
            douyin: platReq === "companion"
              ? []
              : [
                  { id: "dy_f1", nickname: "晚风不睡觉", avatar: "", subtitle: "最近一起聊过视频" },
                  { id: "dy_f2", nickname: "阿喵的日常", avatar: "", subtitle: "互关好友" },
                ],
            bilibili: [],
            companion_targets: deepClone(mockCompanionTargets),
            companion_share_summary: buildMockCompanionShareSummary(),
          };
        }
        if (clean === "history") {
          const p = params?.platform || "all";
          const sort = params?.sort === "ranked" ? "ranked" : "recent";
          const lim = Math.max(1, Math.min(1000, Number(params?.limit || 30)));
          const stF = String(params?.state || "all").toLowerCase();
          const affF = String(params?.affinity || "all").toLowerCase();
          const srcF = String(params?.source || "all").toLowerCase();
          const minS = params?.min_score !== undefined && params?.min_score !== "" ? Number(params.min_score) : null;
          const maxS = params?.max_score !== undefined && params?.max_score !== "" ? Number(params.max_score) : null;
          let items = deepClone(p === "all" ? mockState.history : mockState.history.filter((i) => i.platform === p));
          if (stF && stF !== "all") items = items.filter((i) => String(i.state || "").toLowerCase().includes(stF));
          if (affF && affF !== "all") items = items.filter((i) => String(i.persona_affinity || "").toLowerCase() === affF);
          if (srcF && srcF !== "all") items = items.filter((i) => String(i.source_channel || "").toLowerCase().includes(srcF));
          if (Number.isFinite(minS)) items = items.filter((i) => Number.isFinite(Number(i.self_score)) && Number(i.self_score) >= minS);
          if (Number.isFinite(maxS)) items = items.filter((i) => Number.isFinite(Number(i.self_score)) && Number(i.self_score) <= maxS);
          if (sort === "ranked") {
            items.sort((a, b) => (Number(Boolean(b.pinned)) - Number(Boolean(a.pinned))) || ((b.importance || 0) - (a.importance || 0)) || ((b.updated_at || 0) - (a.updated_at || 0)));
          } else {
            items.sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0));
          }
          const total = items.length;
          const sliced = items.slice(0, lim);
          return {
            items: sliced,
            sort,
            total,
            all_total: mockState.history.length,
            limit: lim,
            has_more: total > sliced.length,
          };
        }
        if (clean === "history/cover-proxy") {
          return { data_uri: "", content_type: "", bytes: 0, cached: false };
        }
        if (clean === "history/search") {
          const q = String(params?.q || "").trim().toLowerCase();
          const p = params?.platform || "all";
          const topK = Math.max(1, Math.min(200, Number(params?.top_k || 50)));
          const pool = deepClone(mockState.history).filter((i) => (p === "all" || i.platform === p));
          const items = pool
            .filter((i) => !q || `${i.title} ${i.author} ${i.summary} ${i.taste_reason || ""}`.toLowerCase().includes(q))
            .slice(0, topK)
            .map((i) => Object.assign(i, { score: 0.91, match_backend: mockConfig.memory.enable_embedding_search ? "fts5+embedding" : "fts5" }));
          return {
            query: q,
            items,
            total: items.length,
            library_total: pool.length,
            top_k: topK,
            fts5_enabled: true,
            embedding_enabled: Boolean(mockConfig.memory.enable_embedding_search),
          };
        }
        if (clean === "history/refresh-candidates") {
          return { items: deepClone(mockState.refreshCandidates), count: mockState.refreshCandidates.length, min_age_days: 7, platform: params?.platform || "all" };
        }
        if (clean === "history/rejected") {
          return { rejected_videos: deepClone(mockState.rejectedVideos), gate_audit: deepClone(mockState.gateAudit), content_hash_collisions: [], collision_sql: "" };
        }
        if (clean === "topics") {
          return { items: deepClone(mockState.topics), count: mockState.topics.length };
        }
        if (clean === "token-usage") {
          const period = String(params?.period || "7d");
          const selDate = String(params?.date || "").trim();
          const selHour = String(params?.hour || "").trim();
          const selScene = String(params?.scene || "").trim();
          const selModel = String(params?.model || "").trim();
          const selStatus = String(params?.status || "all").trim();
          const q = String(params?.q || "").trim().toLowerCase();
          const lim = Math.max(10, Math.min(200, Number(params?.limit || 80)));

          const now = new Date();
          const fmtDay = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
          const todayDay = fmtDay(now);
          const days = [];
          const span = period === "today" ? 1 : (period === "date" ? 1 : (period === "30d" ? 14 : 7));
          for (let i = span - 1; i >= 0; i -= 1) {
            const dt = new Date(now.getTime() - i * 86400000);
            const dayStr = period === "date" && selDate ? selDate : fmtDay(dt);
            const factor = 0.72 + ((i * 37) % 55) / 100;
            const cachedIn = Math.round(8200 * factor);
            const uncachedIn = Math.round(13400 * factor);
            const inTok = cachedIn + uncachedIn;
            const reasonTok = Math.round(1650 * factor);
            const outTok = Math.round(4200 * factor) + reasonTok;
            const totTok = inTok + outTok;
            days.push({
              day: dayStr,
              label: dayStr.slice(5),
              total_tokens: totTok,
              input_tokens: inTok,
              uncached_input_tokens: uncachedIn,
              cached_input_tokens: cachedIn,
              output_tokens: outTok,
              reasoning_tokens: reasonTok,
              total_calls: Math.round(14 * factor),
              reported_calls: Math.round(11 * factor),
              unconfirmed_calls: i === 0 ? 1 : 0,
              error_calls: i === 2 ? 1 : 0,
              avg_latency_ms: Math.round(1650 + (i * 180) % 700),
            });
          }

          const targetDay = selDate || todayDay;
          const hourly = [];
          for (let h = 8; h <= 23; h += 1) {
            const hh = String(h).padStart(2, "0");
            const active = (h === 9 || h === 12 || h === 14 || h === 18 || h === 20 || h === 21 || h === 22);
            const cachedIn = active ? (1100 + (h * 190) % 1600) : 0;
            const inTok = active ? (cachedIn + 1800 + (h * 270) % 2400) : 0;
            const outTok = active ? (780 + (h * 130) % 950) : 0;
            hourly.push({
              hour_key: `${targetDay} ${hh}`,
              label: `${hh}:00`,
              day: targetDay,
              total_tokens: inTok + outTok,
              input_tokens: inTok,
              cached_input_tokens: cachedIn,
              output_tokens: outTok,
              total_calls: active ? (1 + (h % 3)) : 0,
              error_calls: h === 18 ? 1 : 0,
            });
          }

          const allRecent = [
            {
              id: 101,
              created_at: Math.floor(Date.now() / 1000) - 900,
              day_local: targetDay,
              hour_local: `${targetDay} 21`,
              scene: "video_understand_native",
              scene_label: "原生视频理解",
              call_kind: "vlm",
              model_key: "google/gemini-2.5-flash",
              provider_name: "google",
              model_name: "gemini-2.5-flash",
              status: "ok",
              error_type: "",
              usage_source: "reported",
              input_tokens: 14280,
              cached_input_tokens: 6120,
              cache_write_tokens: 0,
              output_tokens: 2860,
              reasoning_tokens: 940,
              total_tokens: 17140,
              cache_reported: true,
              cache_hit_rate: 42.9,
              latency_ms: 3420,
              platform: "bilibili",
              media_key: "bilibili:BV1demo001",
              meta: { tier: "tier1_native" },
            },
            {
              id: 102,
              created_at: Math.floor(Date.now() / 1000) - 2400,
              day_local: targetDay,
              hour_local: `${targetDay} 20`,
              scene: "video_understand_long",
              scene_label: "长视频独立理解",
              call_kind: "vlm",
              model_key: "google/gemini-2.5-flash",
              provider_name: "google",
              model_name: "gemini-2.5-flash",
              status: "ok",
              error_type: "",
              usage_source: "reported",
              input_tokens: 22400,
              cached_input_tokens: 9800,
              cache_write_tokens: 0,
              output_tokens: 3650,
              reasoning_tokens: 1120,
              total_tokens: 26050,
              cache_reported: true,
              cache_hit_rate: 43.8,
              latency_ms: 5180,
              platform: "bilibili",
              media_key: "bilibili:BV1demo002",
              meta: { duration_s: 420 },
            },
            {
              id: 103,
              created_at: Math.floor(Date.now() / 1000) - 4100,
              day_local: targetDay,
              hour_local: `${targetDay} 20`,
              scene: "role_gate_llm",
              scene_label: "角色状态门禁",
              call_kind: "llm",
              model_key: "openai/gpt-4o-mini",
              provider_name: "openai",
              model_name: "gpt-4o-mini",
              status: "ok",
              error_type: "",
              usage_source: "reported",
              input_tokens: 1850,
              cached_input_tokens: 920,
              cache_write_tokens: 0,
              output_tokens: 340,
              reasoning_tokens: 0,
              total_tokens: 2190,
              cache_reported: true,
              cache_hit_rate: 49.7,
              latency_ms: 820,
              platform: "bilibili",
              media_key: "",
              meta: { mode: "browse" },
            },
            {
              id: 104,
              created_at: Math.floor(Date.now() / 1000) - 7200,
              day_local: targetDay,
              hour_local: `${targetDay} 18`,
              scene: "bili_comment_reply",
              scene_label: "B站评论区回复",
              call_kind: "llm",
              model_key: "openai/gpt-4o-mini",
              provider_name: "openai",
              model_name: "gpt-4o-mini",
              status: "error",
              error_type: "TimeoutError",
              usage_source: "unconfirmed",
              input_tokens: 0,
              cached_input_tokens: 0,
              cache_write_tokens: 0,
              output_tokens: 0,
              reasoning_tokens: 0,
              total_tokens: 0,
              cache_reported: false,
              cache_hit_rate: null,
              latency_ms: 15020,
              platform: "bilibili",
              media_key: "bilibili:BV1demo001",
              meta: {},
            },
            {
              id: 105,
              created_at: Math.floor(Date.now() / 1000) - 10800,
              day_local: targetDay,
              hour_local: `${targetDay} 14`,
              scene: "decision_triage",
              scene_label: "决策模型·初筛",
              call_kind: "decision",
              model_key: "gemini_decision/gemini-decision-2",
              provider_name: "gemini_decision",
              model_name: "gemini-decision-2",
              status: "ok",
              error_type: "",
              usage_source: "non_token",
              input_tokens: 0,
              cached_input_tokens: 0,
              cache_write_tokens: 0,
              output_tokens: 0,
              reasoning_tokens: 0,
              total_tokens: 0,
              cache_reported: false,
              cache_hit_rate: null,
              latency_ms: 290,
              platform: "bilibili",
              media_key: "",
              meta: { batches: 1, fast: true },
            },
            {
              id: 106,
              created_at: Math.floor(Date.now() / 1000) - 14400,
              day_local: targetDay,
              hour_local: `${targetDay} 12`,
              scene: "stt_transcribe",
              scene_label: "语音转写",
              call_kind: "stt",
              model_key: "openai_stt/whisper-1",
              provider_name: "openai_stt",
              model_name: "whisper-1",
              status: "ok",
              error_type: "",
              usage_source: "non_token",
              input_tokens: 0,
              cached_input_tokens: 0,
              cache_write_tokens: 0,
              output_tokens: 0,
              reasoning_tokens: 0,
              total_tokens: 0,
              cache_reported: false,
              cache_hit_rate: null,
              latency_ms: 2140,
              platform: "douyin",
              media_key: "douyin:7399001122",
              meta: { chars: 486 },
            },
          ];

          const filteredRecent = allRecent.filter((r) => {
            if (selHour && r.hour_local !== selHour && !r.hour_local.endsWith(` ${selHour}`)) return false;
            if (selScene && r.scene !== selScene) return false;
            if (selModel && r.model_key !== selModel) return false;
            if (selStatus === "ok" && r.status !== "ok") return false;
            if (selStatus === "error" && r.status !== "error") return false;
            if (selStatus === "unconfirmed" && r.usage_source !== "unconfirmed") return false;
            if (selStatus === "low_cache" && !(r.cache_reported && Number(r.cache_hit_rate ?? 100) < 20)) return false;
            if (q && !`${r.scene_label} ${r.scene} ${r.model_key} ${r.media_key} ${r.platform} ${r.error_type}`.toLowerCase().includes(q)) return false;
            return true;
          }).slice(0, lim);

          const bySceneRaw = [
            { scene: "video_understand_native", label: "原生视频理解", call_kind: "vlm", total_tokens: 68400, input_tokens: 55200, cached_input_tokens: 24100, output_tokens: 13200, reasoning_tokens: 3820, total_calls: 22, reported_calls: 22, unconfirmed_calls: 0, non_token_calls: 0, error_calls: 0, avg_tokens_per_call: 3109, avg_latency_ms: 3320, cache_hit_rate: 43.7 },
            { scene: "video_understand_long", label: "长视频独立理解", call_kind: "vlm", total_tokens: 52100, input_tokens: 44800, cached_input_tokens: 19600, output_tokens: 7300, reasoning_tokens: 2240, total_calls: 4, reported_calls: 4, unconfirmed_calls: 0, non_token_calls: 0, error_calls: 0, avg_tokens_per_call: 13025, avg_latency_ms: 5210, cache_hit_rate: 43.8 },
            { scene: "taste_refine", label: "看片口味精评", call_kind: "llm", total_tokens: 24800, input_tokens: 19600, cached_input_tokens: 7400, output_tokens: 5200, reasoning_tokens: 0, total_calls: 18, reported_calls: 18, unconfirmed_calls: 0, non_token_calls: 0, error_calls: 0, avg_tokens_per_call: 1378, avg_latency_ms: 1180, cache_hit_rate: 37.8 },
            { scene: "role_gate_llm", label: "角色状态门禁", call_kind: "llm", total_tokens: 19600, input_tokens: 16200, cached_input_tokens: 8100, output_tokens: 3400, reasoning_tokens: 0, total_calls: 14, reported_calls: 14, unconfirmed_calls: 0, non_token_calls: 0, error_calls: 0, avg_tokens_per_call: 1400, avg_latency_ms: 860, cache_hit_rate: 50.0 },
            { scene: "bili_comment_reply", label: "B站评论区回复", call_kind: "llm", total_tokens: 9400, input_tokens: 7600, cached_input_tokens: 0, output_tokens: 1800, reasoning_tokens: 0, total_calls: 8, reported_calls: 7, unconfirmed_calls: 1, non_token_calls: 0, error_calls: 1, avg_tokens_per_call: 1343, avg_latency_ms: 1420, cache_hit_rate: null },
            { scene: "decision_triage", label: "决策模型·初筛", call_kind: "decision", total_tokens: 0, input_tokens: 0, cached_input_tokens: 0, output_tokens: 0, reasoning_tokens: 0, total_calls: 16, reported_calls: 0, unconfirmed_calls: 0, non_token_calls: 16, error_calls: 0, avg_tokens_per_call: 0, avg_latency_ms: 310, cache_hit_rate: null },
            { scene: "stt_transcribe", label: "语音转写", call_kind: "stt", total_tokens: 0, input_tokens: 0, cached_input_tokens: 0, output_tokens: 0, reasoning_tokens: 0, total_calls: 5, reported_calls: 0, unconfirmed_calls: 0, non_token_calls: 5, error_calls: 0, avg_tokens_per_call: 0, avg_latency_ms: 2150, cache_hit_rate: null },
          ];
          const sceneTotalTok = bySceneRaw.reduce((a, b) => a + b.total_tokens, 0) || 1;
          const byScene = bySceneRaw.map((s) => Object.assign({}, s, { share_pct: Number(((s.total_tokens / sceneTotalTok) * 100).toFixed(1)) }));

          const byModelRaw = [
            { model_key: "google/gemini-2.5-flash", provider_name: "google", model_name: "gemini-2.5-flash", total_tokens: 120500, input_tokens: 100000, cached_input_tokens: 43700, output_tokens: 20500, reasoning_tokens: 6060, total_calls: 26, reported_calls: 26, unconfirmed_calls: 0, non_token_calls: 0, error_calls: 0, avg_tokens_per_call: 4635, avg_latency_ms: 3610, cache_hit_rate: 43.7 },
            { model_key: "openai/gpt-4o-mini", provider_name: "openai", model_name: "gpt-4o-mini", total_tokens: 53800, input_tokens: 43400, cached_input_tokens: 15500, output_tokens: 10400, reasoning_tokens: 0, total_calls: 40, reported_calls: 39, unconfirmed_calls: 1, non_token_calls: 0, error_calls: 1, avg_tokens_per_call: 1379, avg_latency_ms: 1120, cache_hit_rate: 43.3 },
            { model_key: "gemini_decision/gemini-decision-2", provider_name: "gemini_decision", model_name: "gemini-decision-2", total_tokens: 0, input_tokens: 0, cached_input_tokens: 0, output_tokens: 0, reasoning_tokens: 0, total_calls: 16, reported_calls: 0, unconfirmed_calls: 0, non_token_calls: 16, error_calls: 0, avg_tokens_per_call: 0, avg_latency_ms: 310, cache_hit_rate: null },
            { model_key: "openai_stt/whisper-1", provider_name: "openai_stt", model_name: "whisper-1", total_tokens: 0, input_tokens: 0, cached_input_tokens: 0, output_tokens: 0, reasoning_tokens: 0, total_calls: 5, reported_calls: 0, unconfirmed_calls: 0, non_token_calls: 5, error_calls: 0, avg_tokens_per_call: 0, avg_latency_ms: 2150, cache_hit_rate: null },
          ];
          const modelTotalTok = byModelRaw.reduce((a, b) => a + b.total_tokens, 0) || 1;
          const byModel = byModelRaw.map((m) => Object.assign({}, m, { share_pct: Number(((m.total_tokens / modelTotalTok) * 100).toFixed(1)) }));

          const sumTok = bySceneRaw.reduce((a, b) => a + b.total_tokens, 0);
          const sumIn = bySceneRaw.reduce((a, b) => a + b.input_tokens, 0);
          const sumCache = bySceneRaw.reduce((a, b) => a + b.cached_input_tokens, 0);
          const sumOut = bySceneRaw.reduce((a, b) => a + b.output_tokens, 0);
          const sumReason = bySceneRaw.reduce((a, b) => a + b.reasoning_tokens, 0);
          const totalCalls = bySceneRaw.reduce((a, b) => a + b.total_calls, 0);
          const repCalls = bySceneRaw.reduce((a, b) => a + b.reported_calls, 0);
          const unconfCalls = bySceneRaw.reduce((a, b) => a + b.unconfirmed_calls, 0);
          const nonTokCalls = bySceneRaw.reduce((a, b) => a + b.non_token_calls, 0);
          const errCalls = bySceneRaw.reduce((a, b) => a + b.error_calls, 0);
          const cacheInDenom = 135800;

          return {
            ok: true,
            generated_at: new Date().toISOString(),
            period,
            selected_date: period === "date" ? targetDay : (selDate || ""),
            selected_hour: selHour,
            timezone: "Asia/Shanghai",
            budget: {
              today_tokens: days[days.length - 1]?.total_tokens || 25800,
              soft_cap: Number(mockConfig.policy?.daily_token_soft_cap ?? 150000),
              hard_cap: Number(mockConfig.policy?.daily_token_hard_cap ?? 300000),
            },
            summary: {
              total_tokens: sumTok,
              input_tokens: sumIn,
              uncached_input_tokens: Math.max(0, sumIn - sumCache),
              cached_input_tokens: sumCache,
              cache_write_tokens: 1850,
              output_tokens: sumOut,
              reasoning_tokens: sumReason,
              total_calls: totalCalls,
              ok_calls: totalCalls - errCalls,
              error_calls: errCalls,
              reported_calls: repCalls,
              unconfirmed_calls: unconfCalls,
              non_token_calls: nonTokCalls,
              avg_tokens_per_call: repCalls > 0 ? Math.round(sumTok / repCalls) : 0,
              avg_latency_ms: 1840,
              cache_reported_calls: 58,
              cache_input_tokens: cacheInDenom,
              cache_hit_rate: Number(((sumCache / cacheInDenom) * 100).toFixed(1)),
              confirmed_rate: (repCalls + unconfCalls) > 0 ? Number(((repCalls / (repCalls + unconfCalls)) * 100).toFixed(1)) : null,
            },
            comparison: {
              label: period === "today" ? "较前一日" : (period === "30d" ? "较前 30 日" : "较前 7 日"),
              prev_total_tokens: 155100,
              delta_tokens: sumTok - 155100,
              delta_pct: Number((((sumTok - 155100) / 155100) * 100).toFixed(1)),
              prev_total_calls: 79,
              delta_calls: totalCalls - 79,
            },
            daily: days,
            hourly,
            by_scene: byScene,
            by_model: byModel,
            recent: filteredRecent,
            filters: {
              scenes: bySceneRaw.map((s) => ({ key: s.scene, label: s.label })),
              models: byModelRaw.map((m) => m.model_key),
            },
          };
        }
        if (clean === "auth/bilibili/qr/poll" || clean === "auth/douyin/qr/poll") {
          mockState.pollCount += 1;
          if (mockState.pollCount === 2) {
            return { status: "scanned", message: "预览演示：已扫码，请在手机上确认…" };
          }
          if (mockState.pollCount >= 3) {
            if (clean.includes("bilibili")) mockState.biliLoggedIn = true;
            else mockState.douyinLoggedIn = true;
            return {
              status: "logged_in",
              message: "登录成功（预览演示）",
              account: { uid: "demo_1", nickname: clean.includes("bilibili") ? "演示B站小号" : "演示抖音小号", avatar: "", level: 5 },
            };
          }
          return { status: "waiting", message: "预览演示：等待手机扫码…" };
        }
        return {};
      },
      async apiPost(ep, body = {}) {
        const clean = normalizeEndpoint(ep);
        await new Promise((r) => setTimeout(r, 180));
        if (clean === "config") {
          const patchCopy = deepClone(body);
          if (patchCopy.comment_interact && Array.isArray(patchCopy.comment_interact.whitelist_bindings)) {
            const seen = new Map();
            const ordered = [];
            for (const item of patchCopy.comment_interact.whitelist_bindings) {
              const parsed = parseMockBindingEntry(item);
              const str = formatMockBindingString(parsed);
              if (seen.has(parsed.bili_mid)) {
                ordered[seen.get(parsed.bili_mid)] = str;
              } else {
                seen.set(parsed.bili_mid, ordered.length);
                ordered.push(str);
              }
            }
            patchCopy.comment_interact.whitelist_bindings = ordered;
          }
          mergeDeep(mockConfig, patchCopy);
          return { saved: true, config: deepClone(mockConfig) };
        }
        if (clean === "preset") {
          const map = {
            qq_watch_only: { qq: "off", biliQq: "off", dy: "off", auto: false, summary: "已切换为「QQ 轻体验」：聊天发抖音/B站链接自动看懂，不开启定时刷视频与主动推送。" },
            qq_smart_bili: { qq: "message_only", biliQq: "smart_video_miniapp_link", dy: "off", auto: false, summary: "已切换为「QQ 陪伴主力」：B 站短片直发短视频 → QQ 小程序卡片 → 纯净链接，开启角色状态门禁。" },
            card_dm_chat_qq: { qq: "message_only", biliQq: "smart_video_miniapp_link", dy: "card_only", auto: false, summary: "已切换为「跨端默契」：抖音私信发卡片，B 站直发 QQ，并在 QQ 自然聊感想。" },
            full_auto: { qq: "message_only", biliQq: "smart_video_miniapp_link", dy: "card_and_message", auto: true, summary: "已切换为「全自动角色节奏陪伴」：开启状态门禁动态巡航与 B 站 QQ 智能分享。" },
          };
          const chosen = map[body.preset] || map.qq_smart_bili;
          mockConfig.proactive.qq_share_mode = chosen.qq;
          mockConfig.proactive.bilibili_qq_share_mode = chosen.biliQq;
          mockConfig.proactive.douyin_share_mode = chosen.dy;
          mockConfig.proactive.auto_browse_enabled = chosen.auto;
          return { preset: body.preset, summary: chosen.summary, config: deepClone(mockConfig) };
        }
        if (clean === "auth/bilibili/qr/start") {
          mockState.pollCount = 0;
          const mockUrl = "https://passport.bilibili.com/h5-app/passport/login/scan?navhide=1&qrcode_key=demo_preview_key";
          return {
            session_id: "demo-bili-" + Date.now(),
            qr_data_uri: demoQrUri,
            qr_url: mockUrl,
            app_deep_link: `bilibili://browser/?url=${encodeURIComponent(mockUrl)}`,
            expires_in_s: 180,
            status: "waiting",
            message: "请使用手机扫码、复制登录链接，或发到我的 QQ",
          };
        }
        if (clean === "auth/douyin/qr/start") {
          mockState.pollCount = 0;
          return {
            session_id: "demo-dy-" + Date.now(),
            qr_data_uri: demoQrUri,
            qr_url: "https://aweme.snssdk.com/passport/web/login/qrcode/?token=demo_preview_token",
            expires_in_s: 180,
            status: "waiting",
            message: "请使用手机抖音扫码，或点击「发到我的 QQ」相册识码",
          };
        }
        if (clean === "auth/bilibili/logout") {
          mockState.biliLoggedIn = false;
          mockState.roomAccessGrants = {};
          return { logged_out: true };
        }
        if (clean === "auth/douyin/logout") {
          mockState.douyinLoggedIn = false;
          mockState.dyEnabled = false;
          return { logged_out: true };
        }
        if (clean === "auth/bilibili/cookie") {
          const rawStr = String(body.cookie_str || body.raw_cookie || "").trim();
          if (!rawStr) throw new Error("请先粘贴登录凭证或拖入凭证文件");
          mockState.biliLoggedIn = true;
          return {
            ok: true,
            auto_refresh_ready: Boolean(String(body.refresh_token || "").trim()),
            format: "header",
            message: "B 站账号导入成功（预览演示）",
            account: { uid: "demo_bili", nickname: "演示B站小号", avatar: "" },
          };
        }
        if (clean === "auth/douyin/cookie") {
          const rawStr = String(body.cookie_str || body.raw_cookie || "").trim();
          if (!rawStr) throw new Error("请先粘贴登录凭证或拖入凭证文件");
          mockState.douyinLoggedIn = true;
          return {
            ok: true,
            cached_offline: false,
            message: "抖音账号导入成功（预览演示）",
            account: { uid: "demo_dy_01", nickname: "演示抖音小号", avatar: "", verified: true },
          };
        }
        if (clean === "auth/qr/push-qq") {
          return {
            ok: true,
            platform: String(body.platform || "bilibili"),
            message: "已将登录二维码与授权链接发送到你的 QQ（预览演示）",
          };
        }
        if (clean === "platform/toggle") {
          if (body.platform === "bilibili") {
            throw new Error("B站已统一在 QQ 内完成双向分享与观看，不再启用独立 B 站私信通道");
          }
          mockState.dyEnabled = Boolean(body.enable);
          if (body.watched_friend) {
            mockConfig.douyin_dm.watched_conversations = [body.watched_friend];
            mockConfig.proactive.douyin_target_friend_name = body.watched_friend;
          }
          return { platform: "douyin", id: "douyin_main", enabled: Boolean(body.enable), running: Boolean(body.enable), message: body.enable ? "抖音私信通道已开启" : "抖音私信通道已暂停" };
        }
        if (clean === "test/watch") {
          const detected = detectUrlPlatform(body.url) || "bilibili";
          return {
            ok: true,
            platform: detected,
            media_id: detected === "bilibili" ? "BV1preview99" : "739999888777",
            title: detected === "bilibili" ? "【预览演示】十分钟看懂手冲咖啡的萃取秘密" : "【预览演示】晚霞下的海边公路自驾随拍",
            author: detected === "bilibili" ? "演示咖啡研究所" : "演示旅行日志",
            duration_s: 96,
            summary: "这是一条预览模式返回的示例看片报告：清晰拆解了画面节奏、口播要点、配乐情绪与热评梗点。在 AstrBot 内打开本页面后会实时解析你粘贴的真实链接。",
            visual_highlights: ["开场特写呈现温暖色调与稳定运镜", "中段穿插对比字幕清晰标出关键步骤", "结尾收束在氛围感空镜，节奏利落"],
            spoken_points: ["核心原则是控制水温与节奏，不必盲目追求昂贵器材", "作者特意提醒新手最容易踩的两个小误区"],
            mood_and_bgm: "轻快放松的 Lo-Fi 吉他伴奏，整体氛围治愈柔和",
            notable_comments: ["热评 1：眼睛学会了，明天就让手试试", "热评 2：这个配乐一响直接想出门吹风了"],
            timeline: [
              { at: 5, text: "开场展示手冲滤杯与 92°C 水温准备" },
              { at: 38, text: "闷蒸 30 秒，对比粉床鼓包与注水速度差异" },
              { at: 84, text: "成品试喝并总结两个新手避坑要点" },
            ],
            audio_status: "speech",
            impression: "画面很舒服，节奏不拖沓，听完真的有点想明天早上自己冲一杯。",
            self_score: 8.4,
            persona_affinity: "love",
            taste_reason: "步骤实用、氛围放松，适合分享聊日常",
            digest_version: 1,
            tname: detected === "bilibili" ? "美食" : "生活",
            is_pure_ad: false,
            mode_used: "native_video_stream",
            confidence: "high",
            elapsed_s: 4.2,
            share_url: safeHttpUrl(body.url) || "https://www.bilibili.com/",
          };
        }
        if (clean === "watchlist/add") {
          const target = String(body.target || "").trim();
          if (!target) throw new Error("请先输入视频链接、BV 号或主题");
          const item = {
            id: mockState.nextWatchlistId++,
            platform: detectUrlPlatform(target) || "bilibili",
            media_key: "",
            target_ref: target,
            title_hint: "",
            note: String(body.note || "").trim(),
            recommender: "面板添加",
            state: "pending",
            created_at: Math.floor(Date.now() / 1000),
            expires_at: Math.floor(Date.now() / 1000) + 259200,
          };
          mockState.watchlist.unshift(item);
          return { added: true, item: deepClone(item) };
        }
        if (clean === "watchlist/delete") {
          const id = Number(body.id);
          const before = mockState.watchlist.length;
          mockState.watchlist = mockState.watchlist.filter((item) => item.id !== id);
          return { deleted: mockState.watchlist.length < before, id };
        }
        if (clean === "test/selftest") {
          return {
            summary_text: "预览演示：5 / 5 项检查全部通过",
            checks: [
              { name: "抖音快读接口", ok: true, detail: "连接正常", latency_ms: 82 },
              { name: "哔哩哔哩直连通道", ok: true, detail: "视频/字幕/弹幕接口畅通", latency_ms: 54 },
              { name: "视频理解大脑", ok: true, detail: "gemini-2.5-flash 可用（非流式请求 · 60s 总超时）", latency_ms: 190 },
              { name: "陪伴插件联动", ok: true, detail: "已检测到 private_companion v7.5.8", latency_ms: 4 },
              { name: "本地缓存与记录库", ok: true, detail: "读写正常", latency_ms: 6 },
            ],
          };
        }
        if (clean === "test/role-gate") {
          const mode = String(body.mode || "browse");
          const sharedSnap = {
            companion_connected: true,
            companion_version: "7.5.9",
            role_name: "演示角色",
            local_time: { iso: new Date().toISOString().slice(0, 16).replace("T", " "), weekday: "周二", period: "下午" },
            role_state: { state: "active", stale: false, energy: "充沛", busy: "空闲", mood: "愉悦放松", location: "书房", sleep: "清醒" },
            sleep_execution_state: "awake",
            life_lease: null,
            calendar_count: 1,
            calendar_preview: [{ kind: "role_plan", title: "晚饭后散步", start: "19:30", end: "20:15" }],
            active_activities_count: 0,
            foreground_busy: false,
            quiet_hours_active: false,
            proactive_denied: false,
            minutes_since_last_user_msg: 42,
            unanswered_proactive_count: 0,
          };
          if (mode === "comment_reply") {
            const repliedToday = mockState.commentInteractions.filter((x) => x.decision === "replied" || x.decision === "reply").length;
            return {
              mode: "comment_reply",
              allow_reply: true,
              max_replies_this_round: 2,
              tone_hint: "轻松自然、带点俏皮",
              reason: "预览演示：当前空闲且心情轻松，适合去 B 站评论区回复 1~2 条友好的 @ 提及。",
              suggested_recheck_minutes: 35,
              tier: "tier1_llm",
              provider_used: mockConfig.role_gate.judge_provider_id || "gemini-flash-vision",
              cached: false,
              daily_replies_used: repliedToday,
              daily_reply_limit: mockConfig.comment_interact.daily_reply_limit,
              reply_quota_remaining: mockConfig.comment_interact.daily_reply_limit < 0
                ? -1
                : Math.max(0, mockConfig.comment_interact.daily_reply_limit - repliedToday),
              snapshot_summary: sharedSnap,
            };
          }
          const preview = {
            mode: "browse",
            allow_browse: true,
            allow_share: true,
            share_count_hint: 2,
            reason: "预览演示：刚忙完下午的日程，精力充沛且心情轻松，很适合刷一会儿 B 站并顺手分享 2 条有趣视频到 QQ。",
            suggested_recheck_minutes: 110,
            mood_keywords: ["治愈猫咪", "独立游戏", "轻松日常"],
            platform_preference: "bilibili",
            tier: "tier1_llm",
            provider_used: mockConfig.role_gate.judge_provider_id || "gemini-flash-vision",
            cached: false,
            daily_shares_used: 1,
            daily_share_limit: mockConfig.proactive.daily_share_limit,
            share_quota_remaining: mockConfig.proactive.daily_share_limit < 0
              ? -1
              : Math.max(0, mockConfig.proactive.daily_share_limit - 1),
            snapshot_summary: sharedSnap,
          };
          mockState.lastRoleDecision = preview;
          return preview;
        }
        if (clean === "comment-interact/run") {
          if (String(body.action || "").trim() === "recheck_visibility") {
            const nowSec = Math.floor(Date.now() / 1000);
            const targetRpid = body.rpid !== undefined && body.rpid !== null && String(body.rpid).trim() !== ""
              ? String(body.rpid).trim()
              : "";
            const updatedRows = [];
            if (targetRpid) {
              const row = mockState.commentInteractions.find((x) => String(x.rpid) === targetRpid);
              if (!row) throw new Error("未找到对应的评论区互动记录");
              row.visibility_checked_at = nowSec;
              if (row.visibility_status === "under_review" || row.visibility_status === "pending") {
                row.visibility_status = "visible";
                row.remote_state = 0;
                row.visibility_detail = "预览复核：已通过审核，登录态 state=0 且游客视角公开可见";
              } else if (row.visibility_status === "shadow_hidden") {
                row.visibility_detail = "预览复核：仍为 state=17（仅自己可见），游客视角不可见";
              }
              updatedRows.push(deepClone(row));
            } else {
              const candidates = mockState.commentInteractions
                .filter((x) => (x.decision === "reply" || x.decision === "replied") && Number(x.posted_rpid || 0) > 0)
                .slice(0, 5);
              for (const row of candidates) {
                row.visibility_checked_at = nowSec;
                if (row.visibility_status === "under_review" || row.visibility_status === "pending") {
                  row.visibility_status = "visible";
                  row.remote_state = 0;
                  row.visibility_detail = "批量复核：已转正为 state=0，双视角公开可见";
                }
                updatedRows.push(deepClone(row));
              }
            }
            return {
              action: "recheck_visibility",
              checked_count: updatedRows.length,
              updated: updatedRows,
              interaction: updatedRows[0] || null,
            };
          }
          const reqPlatform = String(body.platform || "bilibili").toLowerCase();
          if (reqPlatform === "douyin") {
            if (!mockConfig.comment_interact.douyin_enabled) {
              return {
                platform: "douyin",
                status: "disabled",
                dry_run: Boolean(body.dry_run),
                fetched_count: 0,
                actionable_count: 0,
                replied_count: 0,
                skipped_count: 0,
                failed_count: 0,
                reason: "抖音评论区 @ 互动默认关闭，请先在「详细设置 → 高级抖音配置」中开启并配置主人标识。",
                items: [],
              };
            }
            return {
              platform: "douyin",
              status: "no_actionable_items",
              dry_run: Boolean(body.dry_run),
              fetched_count: 0,
              actionable_count: 0,
              replied_count: 0,
              skipped_count: 0,
              failed_count: 0,
              reason: "预览试查完成：近期没有新的抖音主人/白名单 @ 或评论回复消息。",
              items: [],
            };
          }
          return {
            status: "ok",
            dry_run: Boolean(body.dry_run),
            fetched_count: 2,
            actionable_count: 1,
            replied_count: 1,
            skipped_count: 1,
            failed_count: 0,
            gate: {
              allow_reply: true,
              max_replies_this_round: 2,
              tone_hint: "轻松自然",
              reason: "预览演练：角色当前空闲轻松，检测到 1 条待回复的友好 @ 提及（演练模式未真实发出评论）。",
            },
            items: [
              {
                rpid: 200099,
                bvid: "BV1demo001",
                sender_name: "路人阿橘",
                incoming_text: "@演示B站小号 这只橘猫偷喝奶泡太可爱啦",
                reply_text: "哈哈对呀，它喝完还一脸淡定地擦嘴，演得跟没事猫一样！",
                decision: body.dry_run ? "dry_run_reply" : "reply",
                reason: "友好日常互动",
                matched_companion_user: "小陈",
                provider_used: mockConfig.comment_interact.reply_provider_id || "gemini-flash-vision",
                provider_source: mockConfig.comment_interact.reply_provider_id ? "explicit" : "session_chat",
                persona_name: "演示角色",
              },
            ],
          };
        }
        if (clean === "history/pin") {
          const mk = String(body.media_key || "");
          const pinned = Boolean(body.pinned);
          const found = mockState.history.find((h) => h.media_key === mk);
          if (!found) throw new Error("未找到对应的视频记忆记录");
          found.pinned = pinned;
          found.importance = pinned ? Math.max(1.0, Number(found.importance || 0.8) + 0.25) : Math.max(0.5, Number(found.importance || 0.9) - 0.25);
          return { media_key: mk, pinned, importance: found.importance, item: deepClone(found) };
        }
        if (clean === "history/refresh") {
          const mk = String(body.media_key || "");
          mockState.refreshCandidates = mockState.refreshCandidates.filter((c) => c.media_key !== mk);
          return { ok: true, media_key: mk, digest_version: 2, skipped: false };
        }
        if (clean === "history/retry") {
          const mk = String(body.media_key || "");
          const found = mockState.history.find((h) => h.media_key === mk);
          if (!found) throw new Error("未找到对应的历史视频记录");
          if (found.state === "failed") found.state = "watched";
          found.digest_version = Number(found.digest_version || 1) + 1;
          found.updated_at = Date.now();
          return { media_key: mk, elapsed_s: 1.8, item: deepClone(found) };
        }
        if (clean === "taste/profile") {
          const mode = String(body.mode || "replace").toLowerCase();
          if (mode === "merge") {
            for (const b of ["interests", "dislikes", "explore_seeds"]) {
              const incoming = Array.isArray(body[b]) ? body[b] : [];
              const existing = mockState.interestProfile[b] || [];
              const seen = new Set(existing.map((e) => String(e.topic || "").toLowerCase()));
              for (const entry of incoming) {
                const topic = String(entry?.topic || "").trim();
                if (topic && !seen.has(topic.toLowerCase())) {
                  existing.push({ topic, source: entry?.source || "persona_draft", evidence: String(entry?.evidence || "") });
                  seen.add(topic.toLowerCase());
                }
              }
              mockState.interestProfile[b] = existing;
            }
          } else {
            mockState.interestProfile = {
              interests: Array.isArray(body.interests) ? deepClone(body.interests) : [],
              dislikes: Array.isArray(body.dislikes) ? deepClone(body.dislikes) : [],
              explore_seeds: Array.isArray(body.explore_seeds) ? deepClone(body.explore_seeds) : [],
              persona_name: String(body.persona_name || mockState.interestProfile.persona_name || ""),
              updated_at: Math.floor(Date.now() / 1000),
            };
          }
          const p = mockState.interestProfile;
          const summaryParts = [];
          if (p.interests.length) summaryParts.push(`偏爱：${p.interests.map((x) => x.topic).join("、")}`);
          if (p.dislikes.length) summaryParts.push(`少看：${p.dislikes.map((x) => x.topic).join("、")}`);
          if (p.explore_seeds.length) summaryParts.push(`探索种子：${p.explore_seeds.map((x) => x.topic).join("、")}`);
          return { profile: deepClone(p), prompt_preview: summaryParts.join("；"), mode };
        }
        if (clean === "taste/profile/draft") {
          return {
            draft: {
              interests: [
                { topic: "手作甜点教程", source: "persona_draft", evidence: "贴合人设中提到的手作料理喜好" },
              ],
              dislikes: [
                { topic: "引战吐槽", source: "persona_draft", evidence: "人设对吵闹引战内容兴致偏低" },
              ],
              explore_seeds: [
                { topic: "城市夜游 Vlog", source: "persona_draft", evidence: "与治愈慢节奏审美相近的新方向" },
              ],
            },
            persona_name: "演示角色",
            count: 3,
          };
        }
        if (clean === "history/restore") {
          const mk = String(body.media_key || "");
          mockState.rejectedVideos = mockState.rejectedVideos.filter((r) => r.media_key !== mk);
          return { restored: true, media_key: mk, state: "watched" };
        }
        if (clean === "history/archive") {
          const dry = Boolean(body.dry_run !== false);
          return { dry_run: dry, candidate_count: 0, archived_count: 0, media_keys: [], max_age_days: Number(body.max_age_days || 180), max_importance: Number(body.max_importance ?? 0.6) };
        }
        if (clean === "topics/synthesize") {
          return { ok: true, status: "ok", synthesized: deepClone(mockState.topics), skipped: [], errors: [] };
        }
        if (clean === "breaker/reset") {
          if (String(body.action || "").trim() === "set_emergency_read_only") {
            const enableRo = Boolean(body.enabled);
            mockState.biliRisk.emergency_read_only = enableRo;
            mockState.biliRisk.emergency_reason = enableRo ? String(body.reason || "控制台手动切换") : "";
            mockState.biliRisk.emergency_triggered_by = enableRo ? "manual" : "";
            mockState.biliRisk.emergency_updated_at = Math.floor(Date.now() / 1000);
            return {
              cleared: false,
              emergency_read_only: enableRo,
              bili_risk: deepClone(mockState.biliRisk),
            };
          }
          mockState.breakers = [];
          mockState.biliRisk.active_cooldowns = [];
          mockState.biliRisk.account_cooldown_remaining_s = 0;
          mockState.biliRisk.account_cooldown_reason = "";
          mockState.biliRisk.account_backoff_streak = 0;
          mockState.biliRisk.shadow_hidden_streak = 0;
          return { cleared: true };
        }
        if (clean === "bilibili/room-access") {
          const durationOptions = ["2h", "24h", "never"];
          if (!mockState.biliLoggedIn) {
            mockState.roomAccessGrants = {};
            return { available: false, targets: [], duration_options: durationOptions };
          }
          const action = String(body.action || "list").trim();
          const selector = String(body.selector || "").trim();
          const demoTargets = mockCompanionTargets
            .filter((t) => t.proactive_authorized)
            .map((t, idx) => ({
              selector: `mock-room-${t.id}`,
              label: `${t.role_name || "演示角色"} · qq · 账号 …0001 · 私聊 …${String(t.id).slice(-4)} · demo0${idx + 1}`,
            }));
          const validSelectors = new Set(demoTargets.map((t) => t.selector));
          const nowMs = Date.now();
          for (const [key, grant] of Object.entries(mockState.roomAccessGrants)) {
            if (!validSelectors.has(key) || (grant && !grant.never_expire && Number(grant.expires_at_ms || 0) <= nowMs)) {
              delete mockState.roomAccessGrants[key];
            }
          }
          if (action === "grant") {
            if (!validSelectors.has(selector)) throw new Error("未找到对应的私聊窗口");
            const rawDur = String(body.duration || "2h").trim();
            const mode = durationOptions.includes(rawDur) ? rawDur : "2h";
            const neverExpire = mode === "never";
            const ttlSec = mode === "24h" ? 86400 : 7200;
            mockState.roomAccessGrants[selector] = {
              duration_mode: mode,
              never_expire: neverExpire,
              expires_at_ms: neverExpire ? null : nowMs + ttlSec * 1000,
            };
          } else if (action === "revoke") {
            if (!validSelectors.has(selector)) throw new Error("未找到对应的私聊窗口");
            delete mockState.roomAccessGrants[selector];
          }
          const targets = demoTargets.map((t) => {
            const grant = mockState.roomAccessGrants[t.selector] || null;
            const active = Boolean(grant);
            const neverExpire = Boolean(grant && grant.never_expire);
            const secondsLeft = (!grant || neverExpire)
              ? 0
              : Math.max(0, Math.ceil((Number(grant.expires_at_ms || 0) - Date.now()) / 1000));
            return {
              selector: t.selector,
              active,
              label: t.label,
              seconds_left: secondsLeft,
              duration_mode: grant ? grant.duration_mode : "",
              never_expire: neverExpire,
            };
          });
          return {
            available: true,
            targets,
            duration_options: durationOptions,
          };
        }
        if (clean === "ui/theme") {
          mockState.uiTheme = normalizeThemeChoice(body.theme);
          return { theme: mockState.uiTheme };
        }
        return {};
      },
    };
  }

  /* ========================================================================
     3. Application State
     ======================================================================== */

  const state = {
    bridge: null,
    isStandalone: false,
    activeTab: "overview",
    activeSettingsPage: "general-basic",
    wizardStep: 1,
    wizardVisited: new Set([1]),
    wizardVerified: { watch: false, selftest: false },
    wizardDataLoaded: false,
    status: null,
    providers: {
      chat_providers: [],
      stt_providers: [],
      embedding_providers: [],
      active_stt_provider_id: "",
      active_embedding_provider_id: "",
      effective_embedding_provider_id: "",
      decision_supported: false,
      decision_providers: [],
      active_decision_provider_id: "",
      configured_decision_provider_id: "",
      effective_decision_provider_id: "",
      effective_decision_supports_multimodal: false,
      active_chat_provider_id: "",
      active_chat_provider_name: "",
    },
    config: null,
    configSnapshot: null,
    settingsDirty: false,
    settingsFallbackProviders: [],
    fallbackHydrated: false,
    settingsDecisionScenes: [...ALL_DECISION_SCENES],
    settingsCompanionTargets: [],
    companionTargetsLoaded: false,
    companionTargetsLoading: false,
    companionShareSummary: null,
    friends: { douyin: [], bilibili: [], companion_targets: [] },
    friendsLoaded: false,
    history: [],
    historyView: "wall",
    historyPlatform: "all",
    historySort: "recent",
    historyState: "all",
    historyAffinity: "all",
    historySource: "all",
    historyScoreBand: "all",
    historyLimit: 30,
    historyTotal: 0,
    historyAllTotal: 0,
    historyHasMore: false,
    historyQuery: "",
    historySearchActive: false,
    historySearchMeta: null,
    retryingKeys: new Set(),
    coverProxyCache: new Map(),
    coverBackfillTimer: null,
    coverBackfillRetries: 0,
    activeMemTab: "topics",
    topics: [],
    refreshCandidates: [],
    rejectedVideos: [],
    gateAudit: [],
    contentHashCollisions: [],
    themeChoice: "auto",
    themeMenuOpen: false,
    themeSaveSeq: 0,
    userPickedTheme: false,
    sandboxDepth: "standard",
    selectedPreset: "",
    selectedDyFriend: "",
    roleGatePreview: null,
    watchlist: [],
    watchlistFilter: "pending",
    watchlistPendingCount: 0,
    taste: null,
    interestProfile: { interests: [], dislikes: [], explore_seeds: [], persona_name: "", updated_at: 0 },
    interestPromptPreview: "",
    interestDraft: null,
    commentInteract: {
      status: null,
      interactions: [],
      recent_verifications: [],
      today_replies: 0,
      daily_reply_limit: 10,
      bindings: [],
      companion_targets: [],
      resolved_default_provider: null,
      douyin: null,
    },
    previewSkinIndex: 0,
    breakerTickTimer: null,
    qr: {
      open: false,
      platform: "douyin",
      mode: "link",
      sessionId: "",
      qrDataUri: "",
      qrUrl: "",
      appDeepLink: "",
      expiresAt: 0,
      totalSeconds: 180,
      pollTimer: null,
      countdownTimer: null,
      loadingTimer: null,
      loadingInFlight: false,
      pushInFlight: false,
      hasErrorOrCaptcha: false,
      manualVerifyRequired: false,
      headlessBlocked: false,
      sessionStarted: false,
      autoRefreshCount: 0,
      runToken: 0,
    },
    logoutInFlight: {
      douyin: false,
      bilibili: false,
    },
    biliRiskBusy: false,
    ciRecheckInFlight: new Set(),
    usage: {
      loaded: false,
      loading: false,
      requestSeq: 0,
      period: "7d",
      date: "",
      hour: "",
      scene: "",
      model: "",
      status: "all",
      q: "",
      trendMode: "daily",
      compMode: "scene",
      detailTab: "recent",
      searchTimer: null,
      data: null,
    },
    confirmResolver: null,
  };

  /* ========================================================================
     4. Bridge Wrapper & 6-Theme Switcher (Aligned with private_companion)
     ======================================================================== */

  const THEME_STORAGE_KEY = "video-watch-theme";
  const COMPANION_THEME_STORAGE_KEY = "companion-v2-theme";
  const THEME_ORDER = ["courtyard", "dawn", "dusk", "night", "walnut", "contrast"];
  const THEME_META = {
    courtyard: { label: "庭院", dark: false, themeColor: "#eef3ec" },
    dawn: { label: "晨雾", dark: false, themeColor: "#f4f1ea" },
    dusk: { label: "暮色", dark: false, themeColor: "#faf1e8" },
    night: { label: "夜读", dark: true, themeColor: "#15171f" },
    walnut: { label: "深林", dark: true, themeColor: "#1d1a16" },
    contrast: { label: "高对比", dark: false, themeColor: "#ffffff" },
  };

  function normalizeThemeChoice(raw) {
    const val = String(raw || "").trim().toLowerCase();
    if (!val || val === "auto" || val === "system") return "auto";
    if (val === "light") return "courtyard";
    if (val === "dark") return "night";
    if (Object.prototype.hasOwnProperty.call(THEME_META, val)) return val;
    return "auto";
  }

  function readSavedThemeChoice() {
    try {
      const own = window.localStorage.getItem(THEME_STORAGE_KEY);
      if (own) return normalizeThemeChoice(own);
      const companionSaved = window.localStorage.getItem(COMPANION_THEME_STORAGE_KEY);
      if (companionSaved) return normalizeThemeChoice(companionSaved);
    } catch (_err) {
      // AstrBot sandboxed/opaque-origin iframe may block localStorage
    }
    return "auto";
  }

  function writeSavedThemeChoice(choice) {
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, choice);
    } catch (_err) {
      // Ignore storage failures in opaque origins
    }
  }

  async function persistThemeToServer(choice) {
    if (!state.bridge) return;
    const seq = ++state.themeSaveSeq;
    try {
      await apiPost("ui/theme", { theme: choice });
    } catch (err) {
      if (seq === state.themeSaveSeq) {
        console.warn("[VideoWatchDashboard] Failed to persist theme preference:", err);
        showToast("主题已切换，但同步保存到服务端失败", "warning");
      }
    }
  }

  function detectHostDarkPreference() {
    const ctx = state.bridge && typeof state.bridge.getContext === "function"
      ? state.bridge.getContext()
      : null;
    if (ctx && typeof ctx.isDark === "boolean") {
      return ctx.isDark;
    }
    const html = document.documentElement;
    if (html.classList.contains("dark") || html.classList.contains("v-theme--dark")) {
      return true;
    }
    return Boolean(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  }

  function resolveEffectiveTheme(choice) {
    const norm = normalizeThemeChoice(choice);
    if (norm === "auto") {
      return detectHostDarkPreference() ? "night" : "courtyard";
    }
    return norm;
  }

  function triggerThemeCrossfade() {
    if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      return;
    }
    const veil = document.createElement("div");
    veil.className = "theme-crossfade";
    document.body.appendChild(veil);
    window.setTimeout(() => veil.remove(), 320);
  }

  function updateThemeSwitcherUi(choice, resolved) {
    const meta = THEME_META[resolved] || THEME_META.courtyard;
    const nameEl = $("theme-current-name");
    if (nameEl) {
      nameEl.textContent = choice === "auto" ? `自动(${meta.label})` : meta.label;
    }
    const autoHint = $("theme-auto-hint");
    if (autoHint) {
      autoHint.textContent = meta.dark ? "当前跟随夜间 · 夜读" : "当前跟随日间 · 庭院";
    }
    document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
      const isSelected = btn.dataset.themeChoice === choice;
      btn.classList.toggle("is-active", isSelected);
      btn.setAttribute("aria-checked", isSelected ? "true" : "false");
    });
    document.querySelectorAll("[data-wiz-theme]").forEach((btn) => {
      const targetChoice = btn.dataset.wizTheme || "";
      const isSelected = targetChoice === choice || (choice !== "auto" && targetChoice === resolved);
      btn.classList.toggle("is-active", isSelected);
      if (btn.getAttribute("role") === "radio") {
        btn.setAttribute("aria-checked", isSelected ? "true" : "false");
      }
    });
  }

  function applyThemeChoice(choice, opts = {}) {
    const { persist = true, animate = false, forcedResolved = "" } = opts;
    const normChoice = normalizeThemeChoice(choice);
    const resolved = forcedResolved || resolveEffectiveTheme(normChoice);
    const meta = THEME_META[resolved] || THEME_META.courtyard;
    const html = document.documentElement;
    const prevResolved = html.getAttribute("data-theme") || "";

    state.themeChoice = normChoice;
    if (persist) {
      state.userPickedTheme = true;
      writeSavedThemeChoice(normChoice);
      persistThemeToServer(normChoice);
    }
    if (animate && prevResolved && prevResolved !== resolved) {
      triggerThemeCrossfade();
    }

    if (prevResolved !== resolved) {
      html.setAttribute("data-theme", resolved);
    }
    const wantScheme = meta.dark ? "dark" : "light";
    if (html.style.colorScheme !== wantScheme) {
      html.style.colorScheme = wantScheme;
    }
    const metaColorScheme = document.querySelector('meta[name="color-scheme"]');
    if (metaColorScheme) metaColorScheme.setAttribute("content", meta.dark ? "dark light" : "light dark");
    const metaThemeColor = $("meta-theme-color");
    if (metaThemeColor) metaThemeColor.setAttribute("content", meta.themeColor);

    updateThemeSwitcherUi(normChoice, resolved);
    const idx = THEME_ORDER.indexOf(resolved);
    if (idx >= 0) state.previewSkinIndex = idx;
  }

  function getFixedContainingBlockTop(el) {
    let node = el ? el.parentElement : null;
    while (node && node !== document.documentElement && node !== document.body) {
      const cs = window.getComputedStyle(node);
      const hasBackdrop = (cs.backdropFilter && cs.backdropFilter !== "none")
        || (cs.webkitBackdropFilter && cs.webkitBackdropFilter !== "none");
      const hasTransform = cs.transform && cs.transform !== "none";
      const hasFilter = cs.filter && cs.filter !== "none";
      const hasPerspective = cs.perspective && cs.perspective !== "none";
      const hasContain = cs.contain && /\b(layout|paint|strict|content)\b/.test(cs.contain);
      const hasWillChange = cs.willChange && /\b(transform|filter|backdrop-filter|perspective)\b/.test(cs.willChange);
      if (hasBackdrop || hasTransform || hasFilter || hasPerspective || hasContain || hasWillChange) {
        return node.getBoundingClientRect().top;
      }
      node = node.parentElement;
    }
    return 0;
  }

  function positionThemePopover() {
    const pop = $("theme-popover");
    if (!pop || pop.hidden) return;
    if (window.getComputedStyle(pop).position !== "fixed") {
      pop.style.removeProperty("--theme-popover-top");
      pop.style.removeProperty("--theme-popover-max-height");
      return;
    }
    const viewportH = window.innerHeight || document.documentElement.clientHeight || 640;
    const topbar = document.querySelector(".topbar");
    const trigger = $("btn-theme-menu");
    const anchorBottom = topbar
      ? topbar.getBoundingClientRect().bottom
      : (trigger ? trigger.getBoundingClientRect().bottom : 64);
    const minPopoverH = Math.min(180, Math.max(120, Math.floor(viewportH * 0.45)));
    const maxAllowedTop = Math.max(8, viewportH - minPopoverH - 12);
    const desiredViewportTop = Math.round(Math.max(8, Math.min(maxAllowedTop, anchorBottom + 6)));
    const cbTop = getFixedContainingBlockTop(pop);
    const cssTop = Math.max(0, Math.round(desiredViewportTop - cbTop));
    const maxHeight = Math.max(120, Math.round(viewportH - desiredViewportTop - 12));
    pop.style.setProperty("--theme-popover-top", `${cssTop}px`);
    pop.style.setProperty("--theme-popover-max-height", `${maxHeight}px`);
  }

  function setThemePopoverOpen(open) {
    const pop = $("theme-popover");
    const btn = $("btn-theme-menu");
    state.themeMenuOpen = Boolean(open);
    if (pop) {
      pop.hidden = !state.themeMenuOpen;
      if (state.themeMenuOpen) {
        positionThemePopover();
      }
    }
    if (btn) btn.setAttribute("aria-expanded", state.themeMenuOpen ? "true" : "false");
  }

  function applyThemeFromHost() {
    applyThemeChoice(state.themeChoice, { persist: false, animate: false });
  }

  function startThemeObserver() {
    const saved = readSavedThemeChoice();
    state.themeChoice = saved;
    applyThemeChoice(saved, { persist: false, animate: false });

    const observer = new MutationObserver((mutations) => {
      for (const m of mutations) {
        if (m.attributeName === "data-theme" || m.attributeName === "class") {
          const html = document.documentElement;
          const attr = String(html.getAttribute("data-theme") || "").toLowerCase();
          // Respect explicit manual user pick; only follow host changes in auto mode
          if (state.themeChoice !== "auto") {
            const expected = resolveEffectiveTheme(state.themeChoice);
            if (attr !== expected) {
              applyThemeChoice(state.themeChoice, { persist: false, animate: false });
            }
            return;
          }
          // Auto mode: map host AstrBot "dark"/"light" onto our "night"/"courtyard" once without re-triggering
          if (attr === "dark" || (attr !== "night" && (html.classList.contains("dark") || html.classList.contains("v-theme--dark")))) {
            applyThemeChoice("auto", { persist: false, animate: false, forcedResolved: "night" });
          } else if (attr === "light") {
            applyThemeChoice("auto", { persist: false, animate: false, forcedResolved: "courtyard" });
          }
          return;
        }
      }
    });
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "class"] });

    if (window.matchMedia) {
      const mq = window.matchMedia("(prefers-color-scheme: dark)");
      const onMqChange = () => {
        if (state.themeChoice === "auto") {
          applyThemeChoice("auto", { persist: false, animate: false });
        }
      };
      if (typeof mq.addEventListener === "function") mq.addEventListener("change", onMqChange);
    }
  }

  async function initBridge() {
    let rawBridge = window.AstrBotPluginView || window.AstrBotPluginPage;
    if (!rawBridge) {
      for (let i = 0; i < 8; i += 1) {
        await new Promise((r) => setTimeout(r, 40));
        rawBridge = window.AstrBotPluginView || window.AstrBotPluginPage;
        if (rawBridge) break;
      }
    }

    if (rawBridge && typeof rawBridge.ready === "function") {
      try {
        await rawBridge.ready();
        state.bridge = rawBridge;
        state.isStandalone = false;
        applyThemeFromHost();
        if (state.userPickedTheme) {
          persistThemeToServer(state.themeChoice);
        }
        return;
      } catch (err) {
        console.warn("[VideoWatchDashboard] Bridge ready failed, falling back to preview mode:", err);
      }
    }

    state.bridge = createStandaloneMockBridge();
    state.isStandalone = true;
    $("standalone-banner").hidden = false;
    applyThemeFromHost();
  }

  async function withTimeout(promise, timeoutMs, label) {
    let timer = null;
    try {
      return await Promise.race([
        promise,
        new Promise((_, reject) => {
          timer = window.setTimeout(() => {
            reject(new Error(`${label || "请求"}等待超时，请稍后再试`));
          }, timeoutMs);
        }),
      ]);
    } finally {
      if (timer) window.clearTimeout(timer);
    }
  }

  async function apiGet(endpoint, params = undefined, timeoutMs = 20000) {
    const ep = normalizeEndpoint(endpoint);
    const req = params !== undefined
      ? state.bridge.apiGet(ep, params)
      : state.bridge.apiGet(ep);
    const res = await withTimeout(req, timeoutMs, "读取数据");
    return unwrapBridgeResponse(res);
  }

  async function apiPost(endpoint, body = {}, timeoutMs = 25000) {
    const ep = normalizeEndpoint(endpoint);
    const res = await withTimeout(state.bridge.apiPost(ep, body), timeoutMs, "执行操作");
    return unwrapBridgeResponse(res);
  }

  /* ========================================================================
     5. Toast & Lightweight In-Page Confirm Modal
     ======================================================================== */

  function showToast(message, type = "info", durationMs = 3400) {
    const container = $("toast-container");
    if (!container) return;
    const item = document.createElement("div");
    item.className = `toast toast-${type}`;
    item.textContent = String(message || "");
    item.title = "点击关闭提示";
    let dismissed = false;
    let timerId = null;
    const dismiss = () => {
      if (dismissed) return;
      dismissed = true;
      if (timerId !== null) window.clearTimeout(timerId);
      item.style.opacity = "0";
      item.style.transform = "translateY(6px)";
      item.style.transition = "opacity 0.2s, transform 0.2s";
      window.setTimeout(() => item.remove(), 220);
    };
    item.addEventListener("click", dismiss);
    container.appendChild(item);
    timerId = window.setTimeout(dismiss, durationMs);
  }

  function askConfirm(title, message, okText = "确认") {
    return new Promise((resolve) => {
      state.confirmResolver = resolve;
      $("confirm-modal-title").textContent = title;
      $("confirm-modal-message").textContent = message;
      $("btn-confirm-ok").textContent = okText;
      $("confirm-modal").hidden = false;
    });
  }

  function closeConfirm(result) {
    $("confirm-modal").hidden = true;
    const resolver = state.confirmResolver;
    state.confirmResolver = null;
    if (resolver) resolver(Boolean(result));
  }

  /* ========================================================================
     6. Tab & Wizard Navigation
     ======================================================================== */

  function switchTab(tabName) {
    if (!["overview", "wizard", "taste", "sandbox", "settings", "usage"].includes(tabName)) return;
    state.activeTab = tabName;
    if (document.body) {
      document.body.dataset.activeTab = tabName;
    }

    document.querySelectorAll(".tab-btn").forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });

    document.querySelectorAll(".tab-panel").forEach((panel) => {
      const active = panel.id === `panel-${tabName}`;
      panel.classList.toggle("is-active", active);
      panel.hidden = !active;
    });

    if (tabName === "wizard") {
      if (!state.wizardDataLoaded) {
        state.wizardDataLoaded = true;
        if (!state.friendsLoaded) loadFriends();
        loadTaste(true);
        loadCommentInteract(true);
      } else if (state.wizardStep === 3 && !state.friendsLoaded) {
        loadFriends();
      }
      renderWizard();
    } else if (tabName === "taste") {
      loadWatchlist();
      loadTaste();
      loadCommentInteract();
    } else if (tabName === "sandbox") {
      if (state.historySearchActive && state.historyQuery.trim()) {
        runHistorySearch(true);
      } else {
        loadHistory();
      }
      renderMemorySummary();
      loadActiveMemoryTab(true);
    } else if (tabName === "settings") {
      if (!state.companionTargetsLoaded && !state.companionTargetsLoading) {
        loadCompanionTargets(false);
      }
      if (state.config && !state.settingsDirty) {
        populateSettingsForm(state.config);
      } else {
        renderCompanionTargetsPicker();
      }
    } else if (tabName === "usage") {
      loadTokenUsage(!state.usage.loaded);
    }
  }

  function switchSettingsPage(pageId) {
    const validPages = [
      "models",
      "general-basic",
      "general-advanced",
      "bili-basic",
      "bili-advanced",
      "douyin-basic",
      "douyin-advanced",
    ];
    if (!validPages.includes(pageId)) return;
    const form = $("settings-form");
    if (form && form.classList.contains("is-searching")) {
      clearSettingsSearch(false);
    }
    state.activeSettingsPage = pageId;

    const subnav = $("settings-subnav");
    if (subnav) {
      subnav.querySelectorAll("[data-settings-page]").forEach((btn) => {
        const active = btn.dataset.settingsPage === pageId;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
    }

    if (form) {
      form.querySelectorAll("[data-settings-pane]").forEach((pane) => {
        const active = pane.dataset.settingsPane === pageId;
        pane.classList.toggle("is-active", active);
        pane.hidden = !active;
      });
    }
  }

  function switchWizardStep(stepNum) {
    const num = Number(stepNum);
    if (![1, 2, 3, 4].includes(num)) return;
    state.wizardStep = num;
    state.wizardVisited.add(num);

    [1, 2, 3, 4].forEach((n) => {
      const pill = $(`step-pill-${n}`);
      const pane = $(`wizard-step-${n}`);
      if (pill) pill.classList.toggle("is-active", n === num);
      if (pane) {
        pane.classList.toggle("is-active", n === num);
        pane.hidden = n !== num;
      }
    });

    const fill = $("wiz-progress-fill");
    if (fill) fill.style.width = `${(num / 4) * 100}%`;

    renderWizard();
    if (num === 3 && !state.friendsLoaded) {
      loadFriends();
    }
  }

  /* ========================================================================
     7. Data Loading
     ======================================================================== */

  async function refreshAll(silent = false) {
    const refreshIcon = document.querySelector("#btn-refresh-all .ico-refresh");
    if (refreshIcon) refreshIcon.classList.add("is-spinning");
    try {
      const [statusData, providersData, configData] = await Promise.all([
        apiGet("status"),
        apiGet("providers").catch(() => ({ chat_providers: [], stt_providers: [], embedding_providers: [] })),
        apiGet("config").catch(() => null),
      ]);

      if (statusData) {
        state.status = statusData;
        const serverTheme = statusData.ui && typeof statusData.ui.theme === "string"
          ? statusData.ui.theme.trim()
          : "";
        if (serverTheme && !state.userPickedTheme) {
          const normServerTheme = normalizeThemeChoice(serverTheme);
          writeSavedThemeChoice(normServerTheme);
          applyThemeChoice(normServerTheme, { persist: false, animate: false });
        }
        if (typeof statusData.watchlist_pending_count === "number") {
          state.watchlistPendingCount = statusData.watchlist_pending_count;
        }
      }
      if (configData) {
        state.config = normalizeConfigShape(configData);
        syncSelectedFriendsFromConfig();
      }
      if (providersData) {
        state.providers = {
          chat_providers: Array.isArray(providersData.chat_providers) ? providersData.chat_providers : [],
          stt_providers: Array.isArray(providersData.stt_providers) ? providersData.stt_providers : [],
          embedding_providers: Array.isArray(providersData.embedding_providers) ? providersData.embedding_providers : [],
          active_stt_provider_id: String(providersData.active_stt_provider_id || ""),
          active_embedding_provider_id: String(providersData.active_embedding_provider_id || ""),
          effective_embedding_provider_id: String(providersData.effective_embedding_provider_id || ""),
          decision_supported: Boolean(providersData.decision_supported),
          decision_providers: Array.isArray(providersData.decision_providers) ? providersData.decision_providers : [],
          active_decision_provider_id: String(providersData.active_decision_provider_id || ""),
          configured_decision_provider_id: String(providersData.configured_decision_provider_id || ""),
          effective_decision_provider_id: String(providersData.effective_decision_provider_id || ""),
          effective_decision_supports_multimodal: Boolean(providersData.effective_decision_supports_multimodal),
          active_chat_provider_id: String(providersData.active_chat_provider_id || ""),
          active_chat_provider_name: String(providersData.active_chat_provider_name || ""),
          configured_long_video_provider_id: String(providersData.configured_long_video_provider_id || ""),
          long_video_threshold_s: Number(providersData.long_video_threshold_s || 180),
        };
      }
      populateJudgeProviderSelects();
      populateVisionProviderSelect();
      populateLongVideoProviderSelect();
      populateSttProviderSelect();
      populateEmbeddingProviderSelect();
      populateDecisionProviderSelect();
      populateSmartLlmSlotSelects();
      populateFallbackProviderPicker();
      if (configData && !state.settingsDirty) {
        state.configSnapshot = deepClone(state.config);
        populateSettingsForm(state.config);
      }

      renderOverview();
      renderWizard();
      renderMemorySummary();
      if (!state.companionTargetsLoaded && !state.companionTargetsLoading) {
        loadCompanionTargets(false);
      }
      if (state.activeTab === "taste") {
        loadWatchlist(true);
        loadTaste(true);
        loadCommentInteract(true);
      } else if (state.activeTab === "sandbox") {
        if (state.historySearchActive && state.historyQuery.trim()) {
          runHistorySearch(true);
        } else {
          loadHistory(true);
        }
        loadActiveMemoryTab(true);
      } else if (state.activeTab === "usage") {
        loadTokenUsage(true);
      }
      if (!silent) showToast("状态已刷新", "success", 2000);
    } catch (err) {
      const connPill = $("connection-pill");
      if (connPill) {
        connPill.dataset.state = "offline";
        connPill.textContent = "连接受限";
      }
      showToast(err.message || "读取状态失败，请稍后重试", "error");
    } finally {
      if (refreshIcon) refreshIcon.classList.remove("is-spinning");
    }
  }

  function normalizeConfigShape(raw) {
    const cfg = deepClone(raw || {});
    if (!cfg.douyin_dm && cfg.dm) {
      cfg.douyin_dm = deepClone(cfg.dm);
    }
    return cfg;
  }

  function syncSelectedFriendsFromConfig() {
    if (!state.config) return;
    const dyTarget = getNested(state.config, "proactive.douyin_target_friend_name", "")
      || (getNested(state.config, "douyin_dm.watched_conversations", [])[0] || "");
    state.selectedDyFriend = String(dyTarget || "").trim();
  }

  function formatProviderLabel(p) {
    if (typeof p === "string") return p.trim();
    const id = String(p?.id || "").trim();
    const model = String(p?.model || "").trim();
    if (id.includes("/")) {
      if (model && !id.toLowerCase().includes(model.toLowerCase())) {
        return `${id} (${model})`;
      }
      return id;
    }
    if (id && model && id.toLowerCase() !== model.toLowerCase()) {
      return `${id}/${model}`;
    }
    return id || model;
  }

  function populateJudgeProviderSelects(forceFromConfig = false) {
    const providers = state.providers.chat_providers || [];
    const cfgVal = String(
      getNested(state.config, "role_gate.judge_provider_id", state.status?.role_gate?.judge_provider_id || "")
    );
    const targets = [$("wiz-rg-provider"), $("cfg-rg-judge-provider")].filter(Boolean);
    for (const sel of targets) {
      const isSettingsSel = sel.id === "cfg-rg-judge-provider";
      const preserveCurrent = !forceFromConfig
        && sel.dataset.hydrated === "1"
        && (isSettingsSel ? state.settingsDirty : sel.dataset.userEdited === "1");
      const currentVal = preserveCurrent ? sel.value : cfgVal;
      sel.innerHTML = "";
      const defOpt = document.createElement("option");
      defOpt.value = "";
      defOpt.textContent = "自动复用陪伴轻量模型（推荐）";
      sel.appendChild(defOpt);
      for (const p of providers) {
        const opt = document.createElement("option");
        opt.value = p.id;
        const base = formatProviderLabel(p) || "未命名模型";
        opt.textContent = p.is_active ? `${base} · 当前对话` : base;
        sel.appendChild(opt);
      }
      if (currentVal && ![...sel.options].some((o) => o.value === currentVal)) {
        const extra = document.createElement("option");
        extra.value = currentVal;
        extra.textContent = currentVal;
        sel.appendChild(extra);
      }
      sel.value = currentVal;
      sel.dataset.hydrated = "1";
    }
  }

  function populateSttProviderSelect(forceFromConfig = false) {
    const sel = $("cfg-stt-provider");
    const hint = $("stt-availability-hint");
    const sttList = Array.isArray(state.providers.stt_providers) ? state.providers.stt_providers : [];
    const mdl = state.status?.model || {};
    const sttAvailable = Boolean(sttList.length > 0 || mdl.stt_available || state.status?.stt_available);

    if (sel) {
      const cfgVal = String(getNested(state.config, "understanding.stt_provider_id", ""));
      const preserveCurrent = !forceFromConfig && state.settingsDirty && sel.dataset.hydrated === "1";
      const currentVal = preserveCurrent ? sel.value : cfgVal;
      sel.innerHTML = "";
      const defOpt = document.createElement("option");
      defOpt.value = "";
      defOpt.textContent = "自动使用 AstrBot 默认 STT";
      sel.appendChild(defOpt);
      for (const p of sttList) {
        const opt = document.createElement("option");
        opt.value = p.id;
        const base = formatProviderLabel(p) || "未命名 STT";
        opt.textContent = p.is_active ? `${base} · 默认` : base;
        sel.appendChild(opt);
      }
      if (currentVal && ![...sel.options].some((o) => o.value === currentVal)) {
        const extra = document.createElement("option");
        extra.value = currentVal;
        extra.textContent = currentVal;
        sel.appendChild(extra);
      }
      sel.value = currentVal;
      sel.dataset.hydrated = "1";
    }

    if (hint) {
      if (sttAvailable) {
        const effSttId = String(mdl.stt_provider_id || state.status?.stt_provider_id || "").trim();
        const sttHit = (effSttId && sttList.find((p) => p.id === effSttId))
          || sttList.find((p) => p.is_active)
          || sttList[0]
          || null;
        const activeLabel = (sttHit ? formatProviderLabel(sttHit) : "")
          || mdl.stt_provider_label
          || effSttId
          || "已配置";
        hint.textContent = `已检测到可用 STT 服务（${activeLabel}），无字幕时可自动转写口播`;
      } else {
        hint.textContent = "暂未检测到 AstrBot STT 服务；如需语音转写，请先在 AstrBot 控制台添加 STT 提供商";
      }
    }
  }

  function updateEmbeddingAvailabilityHint(selectedId) {
    const hint = $("embedding-availability-hint");
    if (!hint) return;
    const embList = Array.isArray(state.providers.embedding_providers) ? state.providers.embedding_providers : [];
    const mem = state.status?.memory || {};
    const embAvailable = Boolean(embList.length > 0 || mem.embedding_available);
    const picked = String(selectedId || "").trim();

    if (embAvailable) {
      let label = "";
      if (picked) {
        const hit = embList.find((p) => p.id === picked);
        label = hit ? formatProviderLabel(hit) : picked;
      } else {
        const effId = String(
          state.providers.effective_embedding_provider_id || mem.effective_embedding_provider_id || ""
        ).trim();
        const hit = (effId && embList.find((p) => p.id === effId))
          || embList.find((p) => p.is_active)
          || embList[0]
          || null;
        label = (hit ? formatProviderLabel(hit) : "")
          || mem.embedding_provider_label
          || effId
          || "默认向量模型";
      }
      hint.textContent = picked
        ? `已指定向量模型（${label}）；在「高级通用」开启「启用向量语义融合检索」后将使用该模型。`
        : `已检测到可用向量模型（${label}）；在「高级通用」开启「启用向量语义融合检索」后自动使用。`;
    } else {
      hint.textContent = "暂未检测到 AstrBot 向量模型；若在 AstrBot 控制台添加后可在此选择，未配置时自动回退关键词检索。";
    }
  }

  function populateEmbeddingProviderSelect(forceFromConfig = false) {
    const sel = $("cfg-embedding-provider");
    const embList = Array.isArray(state.providers.embedding_providers) ? state.providers.embedding_providers : [];
    let currentVal = "";

    if (sel) {
      const cfgVal = String(getNested(state.config, "memory.embedding_provider_id", ""));
      const preserveCurrent = !forceFromConfig && state.settingsDirty && sel.dataset.hydrated === "1";
      currentVal = preserveCurrent ? sel.value : cfgVal;
      sel.innerHTML = "";
      const defOpt = document.createElement("option");
      defOpt.value = "";
      defOpt.textContent = "自动跟随默认向量模型";
      sel.appendChild(defOpt);
      for (const p of embList) {
        const opt = document.createElement("option");
        opt.value = p.id;
        const base = formatProviderLabel(p) || "未命名向量模型";
        const dimText = p.dim ? ` (${p.dim}维)` : "";
        opt.textContent = formatEmbeddingOptionLabel(p);
        opt.title = `${base}${dimText}${p.is_active ? " · 默认" : ""}`;
        sel.appendChild(opt);
      }
      if (currentVal && ![...sel.options].some((o) => o.value === currentVal)) {
        const extra = document.createElement("option");
        extra.value = currentVal;
        extra.textContent = currentVal;
        sel.appendChild(extra);
      }
      sel.value = currentVal;
      sel.dataset.hydrated = "1";
    }

    updateEmbeddingAvailabilityHint(currentVal);
  }

  function resolveLiveDecisionRuntimeState(selectedValOverride) {
    const sel = $("cfg-decision-provider");
    const rawVal = selectedValOverride !== undefined
      ? String(selectedValOverride || "").trim()
      : (sel && sel.dataset.hydrated === "1"
        ? String(sel.value || "").trim()
        : String(getNested(state.config, "decision.provider_id", state.providers.configured_decision_provider_id || "") || "").trim());
    const disabled = isDecisionDisabledValue(rawVal);
    const list = Array.isArray(state.providers.decision_providers) ? state.providers.decision_providers : [];
    const mdl = state.status?.model || {};
    const supported = Boolean(state.providers.decision_supported || mdl.decision_supported || list.length > 0);

    let resolvedObj = null;
    if (!disabled) {
      if (rawVal) {
        resolvedObj = list.find((p) => p.id === rawVal) || null;
      } else {
        const activeId = String(state.providers.active_decision_provider_id || state.providers.effective_decision_provider_id || mdl.decision_provider_id || "").trim();
        resolvedObj = (activeId && list.find((p) => p.id === activeId))
          || list.find((p) => p.is_active)
          || list[0]
          || null;
      }
    }

    const available = Boolean(list.length > 0 || mdl.decision_available);
    const active = Boolean(!disabled && (resolvedObj || (!rawVal && available)));
    const supportsMultimodal = resolvedObj
      ? Boolean(resolvedObj.supports_multimodal)
      : Boolean(!disabled && active && (state.providers.effective_decision_supports_multimodal || mdl.decision_supports_multimodal));
    const label = resolvedObj
      ? (String(resolvedObj.display_label || "").trim() || formatProviderLabel(resolvedObj))
      : (rawVal && !disabled
        ? rawVal
        : (String(mdl.decision_provider_label || state.providers.effective_decision_provider_id || "").trim() || "宿主默认决策模型"));
    const scenes = new Set(
      normalizeDecisionScenes(
        state.settingsDirty
          ? state.settingsDecisionScenes
          : getNested(state.config, "decision.enabled_scenes", state.settingsDecisionScenes)
      )
    );
    return {
      rawVal,
      disabled,
      supported,
      available,
      active,
      missingExplicit: Boolean(!disabled && rawVal && !resolvedObj && list.length > 0),
      supportsMultimodal,
      label,
      scenes,
      list,
    };
  }

  function syncDecisionScenesUi(decStateOverride) {
    const dec = decStateOverride || resolveLiveDecisionRuntimeState();
    const wrap = $("cfg-decision-scenes-wrap");
    const group = $("cfg-decision-scenes");
    const triageLabel = $("decision-scene-triage-label");
    const selectedSet = new Set(normalizeDecisionScenes(state.settingsDecisionScenes));

    if (group) {
      group.querySelectorAll("[data-decision-scene]").forEach((cb) => {
        cb.checked = selectedSet.has(cb.dataset.decisionScene);
      });
    }
    if (wrap) {
      wrap.classList.toggle("is-muted", Boolean(dec.disabled || !dec.active));
    }
    if (triageLabel) {
      triageLabel.textContent = dec.active && !dec.supportsMultimodal
        ? "刷片候选批排（当前模型仅纯文本）"
        : "刷片候选批排与封面预审";
    }
  }

  function updateDecisionAvailabilityAndCrossSlotHints(selectedValOverride) {
    const dec = resolveLiveDecisionRuntimeState(selectedValOverride);
    syncDecisionScenesUi(dec);

    const pill = $("decision-provider-status-pill");
    if (pill) {
      if (dec.disabled) {
        pill.textContent = "已手动关闭";
        pill.className = "mini-badge";
      } else if (dec.missingExplicit) {
        pill.textContent = "指定模型未找到 · 自动回退";
        pill.className = "mini-badge is-warn";
      } else if (dec.active) {
        pill.textContent = dec.supportsMultimodal
          ? `已就绪 · 支持看封面图`
          : `已就绪 · 纯文本`;
        pill.className = "mini-badge is-running";
      } else {
        pill.textContent = dec.supported ? "未配置 · 自动回退" : "宿主未启用 · 自动回退";
        pill.className = "mini-badge";
      }
    }

    const hint = $("decision-availability-hint");
    if (hint) {
      if (dec.disabled) {
        hint.textContent = "已手动关闭决策模型加速；全部场景完全沿用原有对话/视觉模型与本地规则。";
      } else if (dec.missingExplicit) {
        hint.textContent = `未在 AstrBot 已加载决策列表中找到「${dec.rawVal}」，运行时将自动无感回退原有模型与规则。`;
      } else if (dec.active) {
        const modeDesc = dec.supportsMultimodal
          ? "支持 0 输出 Token 批处理与封面多模态预审"
          : "当前为纯文本决策模型，刷片候选初筛将自动走纯文本批排（跳过封面图传入）";
        const srcPrefix = dec.rawVal ? "已指定决策模型" : "自动跟随宿主默认决策模型";
        hint.textContent = `${srcPrefix}（${dec.label}）· ${modeDesc}；仅在已勾选的 ${dec.scenes.size} 个场景生效。`;
      } else {
        hint.textContent = "暂未检测到 AstrBot 决策模型提供商；在 AstrBot 添加决策供应商后即可自动加速，未配置时零延迟回退原有方案。";
      }
    }

    // Cross-slot disambiguation notes on existing cards
    const setOverrideNote = (id, show, text) => {
      const el = $(id);
      if (!el) return;
      el.hidden = !show;
      el.textContent = show ? text : "";
    };
    setOverrideNote(
      "rg-judge-decision-note",
      dec.active && dec.scenes.has("role_gate"),
      `当前优先由决策模型（${dec.label}）极速判定状态门禁，异常或关闭时自动回退此槽位。`
    );
    setOverrideNote(
      "taste-decision-note",
      dec.active && dec.scenes.has("taste_and_gate"),
      `当前优先由决策模型（${dec.label}）执行看后喜好校准与广告/记忆门禁，异常或关闭时自动回退此槽位。`
    );
    setOverrideNote(
      "pick-decision-note",
      dec.active && dec.scenes.has("candidate_triage"),
      `当前优先由决策模型（${dec.label}，${dec.supportsMultimodal ? "含封面预审" : "纯文本批排"}）初筛挑片，异常或关闭时自动回退此槽位。`
    );

    // Sync Wizard Step 2 RoleGate summary line if visible
    const rgHint = $("wiz-rg-summary-hint");
    if (rgHint) {
      const rgMode = String(getNested(state.config, "role_gate.gate_mode", state.status?.role_gate?.gate_mode || "auto"));
      const rgProv = String(getNested(state.config, "role_gate.judge_provider_id", state.status?.role_gate?.judge_provider_id || ""));
      const provText = rgProv ? resolveProviderDisplayName(rgProv) : "自动复用陪伴轻量模型";
      rgHint.textContent = dec.active && dec.scenes.has("role_gate")
        ? `当前：${labelGateMode(rgMode)} · 优先由决策模型（${dec.label}）极速判定，异常回退 ${provText}`
        : `当前：${labelGateMode(rgMode)} · ${provText}`;
    }
  }

  function populateDecisionProviderSelect(forceFromConfig = false) {
    const sel = $("cfg-decision-provider");
    const decList = Array.isArray(state.providers.decision_providers) ? state.providers.decision_providers : [];
    let currentVal = "";

    if (sel) {
      const cfgVal = String(getNested(state.config, "decision.provider_id", "") || "").trim();
      const preserveCurrent = !forceFromConfig && state.settingsDirty && sel.dataset.hydrated === "1";
      currentVal = preserveCurrent ? String(sel.value || "").trim() : cfgVal;
      sel.innerHTML = "";

      const defOpt = document.createElement("option");
      defOpt.value = "";
      defOpt.textContent = "自动跟随默认决策模型（推荐）";
      sel.appendChild(defOpt);

      for (const p of decList) {
        const opt = document.createElement("option");
        opt.value = p.id;
        opt.textContent = formatDecisionOptionLabel(p);
        opt.title = formatDecisionProviderLabel(p);
        sel.appendChild(opt);
      }

      const offOpt = document.createElement("option");
      offOpt.value = "__off__";
      offOpt.textContent = "不启用（沿用原有模型与规则）";
      sel.appendChild(offOpt);

      if (currentVal && ![...sel.options].some((o) => o.value === currentVal)) {
        const extra = document.createElement("option");
        extra.value = currentVal;
        extra.textContent = `${currentVal}（当前未在宿主列表）`;
        sel.insertBefore(extra, offOpt);
      }
      sel.value = currentVal;
      sel.dataset.hydrated = "1";
    }

    updateDecisionAvailabilityAndCrossSlotHints(currentVal);
  }

  function buildGroupedVisionOptionsHtml(currentVal, defaultLabel, includeCurrentFallback = true) {
    const providers = Array.isArray(state.providers.chat_providers) ? state.providers.chat_providers : [];
    const recommendedList = providers.filter((p) => Boolean(p.recommended));
    const otherList = providers.filter((p) => !p.recommended);
    const formatOptionLabel = (p) => {
      const base = formatProviderLabel(p) || "未命名模型";
      return p.is_active ? `${base} · 当前对话` : base;
    };

    const optHtml = [`<option value="">${escapeHtml(defaultLabel)}</option>`];
    if (recommendedList.length > 0) {
      optHtml.push(
        `<optgroup label="推荐看视频模型">`
        + recommendedList
          .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(formatOptionLabel(p))}</option>`)
          .join("")
        + `</optgroup>`
      );
    }
    if (otherList.length > 0) {
      optHtml.push(
        `<optgroup label="其他模型">`
        + otherList
          .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(formatOptionLabel(p))}</option>`)
          .join("")
        + `</optgroup>`
      );
    }
    if (includeCurrentFallback && currentVal && !providers.some((p) => p.id === currentVal)) {
      optHtml.push(`<option value="${escapeHtml(currentVal)}">${escapeHtml(currentVal)}（当前已保存）</option>`);
    }
    return optHtml.join("");
  }

  function updateVisionAvailabilityHint(selectedId) {
    const hint = $("vision-availability-hint");
    if (!hint) return;
    const providers = Array.isArray(state.providers.chat_providers) ? state.providers.chat_providers : [];
    const picked = String(selectedId || "").trim();
    const activeId = String(state.providers.active_chat_provider_id || state.status?.model?.active_provider_id || "").trim();
    const targetObj = picked
      ? providers.find((p) => p.id === picked) || null
      : providers.find((p) => p.id === activeId || p.is_active) || null;
    const mods = (Array.isArray(targetObj?.modalities) ? targetObj.modalities : [])
      .map(labelModality)
      .filter(Boolean);
    const uniqueMods = [...new Set(mods)];
    const capText = uniqueMods.length > 0 ? `（${uniqueMods.join(" · ")}）` : "";

    if (!picked) {
      const activeLabel = resolveProviderDisplayName(activeId) || getActiveChatProviderLabel() || "默认对话模型";
      hint.textContent = `当前将自动跟随对话大脑「${activeLabel}」${capText}，与向导第 1 步实时同步。`;
    } else if (targetObj) {
      const recTag = targetObj.recommended ? "推荐看视频 · " : "";
      hint.textContent = `已指定「${formatProviderLabel(targetObj)}」（${recTag}${uniqueMods.join(" · ") || "通用模型"}），与向导第 1 步实时同步。`;
    } else {
      hint.textContent = `已指定自定义模型「${picked}」，保存后与向导第 1 步同步生效。`;
    }
  }

  function populateVisionProviderSelect(forceFromConfig = false) {
    const sel = $("cfg-vision-provider");
    if (!sel) return;
    const cfgVal = String(
      getNested(state.config, "understanding.vision_provider_id", state.status?.model?.vision_provider_id || "")
    ).trim();
    const preserveCurrent = !forceFromConfig && state.settingsDirty && sel.dataset.hydrated === "1";
    const currentVal = preserveCurrent ? String(sel.value || "").trim() : cfgVal;

    sel.innerHTML = buildGroupedVisionOptionsHtml(currentVal, "自动跟随当前聊天大脑（默认推荐）", true);
    sel.value = currentVal;
    sel.dataset.hydrated = "1";
    updateVisionAvailabilityHint(currentVal);
  }

  function updateLongVideoAvailabilityHint(selectedId, thresholdVal) {
    const hint = $("long-video-availability-hint");
    if (!hint) return;
    const providers = Array.isArray(state.providers.chat_providers) ? state.providers.chat_providers : [];
    const picked = String(selectedId ?? $("cfg-long-video-provider")?.value ?? "").trim();
    const rawThresh = thresholdVal
      ?? $("cfg-long-video-threshold")?.value
      ?? getNested(state.config, "understanding.long_video_threshold_s", 180);
    const parsedThresh = parseInt(String(rawThresh), 10);
    const threshSec = Number.isFinite(parsedThresh) ? Math.max(30, Math.min(3600, parsedThresh)) : 180;
    const approxMin = threshSec % 60 === 0 ? `${threshSec / 60}` : (threshSec / 60).toFixed(1);

    if (!picked) {
      hint.textContent = "未启用独立通道：所有视频统一走「看视频主大脑」；若有按次计费大上下文模型，选这里看长视频更省更稳。";
      return;
    }
    const targetObj = providers.find((p) => p.id === picked) || null;
    const label = targetObj ? formatProviderLabel(targetObj) : picked;
    hint.textContent = `已指定长视频独立通道（${label}），≥ ${threshSec} 秒（约 ${approxMin} 分钟）的视频自动切入，失败自动回退主大脑。`;
  }

  function populateLongVideoProviderSelect(forceFromConfig = false) {
    const sel = $("cfg-long-video-provider");
    if (!sel) return;
    const cfgVal = String(
      getNested(
        state.config,
        "understanding.long_video_provider_id",
        state.providers.configured_long_video_provider_id || ""
      )
    ).trim();
    const preserveCurrent = !forceFromConfig && state.settingsDirty && sel.dataset.hydrated === "1";
    const currentVal = preserveCurrent ? String(sel.value || "").trim() : cfgVal;

    sel.innerHTML = buildGroupedVisionOptionsHtml(currentVal, "未启用（所有视频统一走看视频主大脑）", true);
    sel.value = currentVal;
    sel.dataset.hydrated = "1";

    const threshInput = $("cfg-long-video-threshold");
    const threshVal = (!forceFromConfig && state.settingsDirty && threshInput && threshInput.value !== "")
      ? threshInput.value
      : getNested(state.config, "understanding.long_video_threshold_s", state.providers.long_video_threshold_s || 180);
    updateLongVideoAvailabilityHint(currentVal, threshVal);
  }

  function renderFallbackProviderPills() {
    const wrap = $("cfg-fallback-providers-pills");
    if (!wrap) return;
    const list = Array.isArray(state.settingsFallbackProviders) ? state.settingsFallbackProviders : [];
    if (list.length === 0) {
      wrap.innerHTML = `<span class="fallback-empty-hint">未设置备选降级模型（当前仅使用主大脑）</span>`;
      return;
    }
    wrap.innerHTML = list
      .map((pid, idx) => {
        const label = resolveProviderDisplayName(pid) || pid;
        return `<span class="fallback-pill"><span class="fallback-pill-order">${idx + 1}</span><span>${escapeHtml(label)}</span><button type="button" class="fallback-pill-x" data-remove-fallback-idx="${idx}" aria-label="移除备选模型">×</button></span>`;
      })
      .join("");
  }

  function populateFallbackProviderPicker(forceFromConfig = false) {
    const sel = $("cfg-fallback-provider-select");
    if (sel) {
      const prev = String(sel.value || "").trim();
      sel.innerHTML = buildGroupedVisionOptionsHtml("", "选择一个备选看视频模型…", false);
      if (prev && [...sel.options].some((o) => o.value === prev)) {
        sel.value = prev;
      } else {
        sel.value = "";
      }
    }
    if (forceFromConfig || !state.settingsDirty || !state.fallbackHydrated) {
      const raw = getNested(state.config, "understanding.fallback_provider_ids", []);
      const clean = [];
      const seen = new Set();
      if (Array.isArray(raw)) {
        for (const item of raw) {
          const id = String(item || "").trim();
          if (id && !seen.has(id) && clean.length < 5) {
            seen.add(id);
            clean.push(id);
          }
        }
      }
      state.settingsFallbackProviders = clean;
      state.fallbackHydrated = true;
    }
    renderFallbackProviderPills();
  }

  function handleAddFallbackProvider() {
    const sel = $("cfg-fallback-provider-select");
    if (!sel) return;
    const picked = String(sel.value || "").trim();
    if (!picked) {
      showToast("请先从下拉框选择一个备选模型", "warning", 2000);
      return;
    }
    const list = Array.isArray(state.settingsFallbackProviders) ? [...state.settingsFallbackProviders] : [];
    if (list.includes(picked)) {
      showToast("该模型已在备选降级列表中", "info", 2000);
      sel.value = "";
      return;
    }
    if (list.length >= 5) {
      showToast("最多可添加 5 个备选降级模型", "warning", 2200);
      return;
    }
    list.push(picked);
    state.settingsFallbackProviders = list;
    state.fallbackHydrated = true;
    sel.value = "";
    renderFallbackProviderPills();
    setSettingsDirty(true);
  }

  function getActiveChatProviderLabel() {
    const activeId = String(state.providers.active_chat_provider_id || state.status?.model?.active_provider_id || "").trim();
    if (activeId) {
      const hit = (state.providers.chat_providers || []).find((p) => p.id === activeId);
      if (hit) return formatProviderLabel(hit);
    }
    if (state.providers.active_chat_provider_name) {
      return state.providers.active_chat_provider_name;
    }
    if (activeId) {
      return resolveProviderDisplayName(activeId);
    }
    const activeObj = (state.providers.chat_providers || []).find((p) => p.is_active);
    if (activeObj) return formatProviderLabel(activeObj);
    return "AstrBot 默认对话模型";
  }

  function resolveCommentDefaultProviderLabel() {
    const ciDefaultInfo = state.commentInteract?.resolved_default_provider || null;
    const defId = String(ciDefaultInfo?.provider_id || "").trim();
    if (defId) {
      return resolveProviderDisplayName(defId);
    }
    return String(ciDefaultInfo?.provider_name || getActiveChatProviderLabel() || "").trim();
  }

  function populateSmartLlmSlotSelects(forceFromConfig = false) {
    const providers = state.providers.chat_providers || [];
    const activeChatLabel = getActiveChatProviderLabel();

    const activePill = $("llm-slots-active-pill");
    if (activePill) {
      activePill.textContent = `当前对话模型：${activeChatLabel}`;
      activePill.className = "mini-badge is-running";
    }

    const ciDefaultName = resolveCommentDefaultProviderLabel();

    const slotSpecs = [
      {
        id: "cfg-taste-provider",
        cfgPath: "understanding.taste_provider_id",
        inSettingsForm: true,
        defaults: [
          { value: "", label: "同轮随视频大脑评价（默认）" },
          { value: "__chat__", label: "跟随当前对话模型二次精评", title: `跟随 AstrBot 当前对话模型二次精评（当前：${activeChatLabel}）` },
        ],
      },
      {
        id: "cfg-pick-provider",
        cfgPath: "proactive.pick_provider_id",
        inSettingsForm: true,
        defaults: [
          { value: "", label: "关闭 · 仅规则初筛（默认）" },
          { value: "__chat__", label: "跟随当前对话模型按人格挑片", title: `跟随 AstrBot 当前对话模型按人格挑片（当前：${activeChatLabel}）` },
        ],
      },
      {
        id: "cfg-share-copy-provider",
        cfgPath: "proactive.share_copy_provider_id",
        inSettingsForm: true,
        defaults: [
          { value: "", label: "自动跟随当前对话模型（推荐）", title: `自动跟随 AstrBot 当前对话模型（当前：${activeChatLabel}）` },
        ],
      },
      {
        id: "cfg-topic-provider",
        cfgPath: "memory.topic_digest_provider_id",
        inSettingsForm: true,
        defaults: [
          { value: "", label: "自动跟随默认对话模型（推荐）", title: `自动跟随 AstrBot 默认对话模型（当前：${activeChatLabel}）` },
        ],
      },
      {
        id: "ci-reply-provider",
        cfgPath: "comment_interact.reply_provider_id",
        inSettingsForm: false,
        defaults: [
          { value: "", label: "自动跟随私聊对话模型（推荐）", title: `自动跟随对应私聊的 AstrBot 对话模型（推荐 · 默认：${ciDefaultName}）` },
        ],
      },
      {
        id: "cfg-bili-reply-provider",
        cfgPath: "comment_interact.reply_provider_id",
        inSettingsForm: true,
        defaults: [
          { value: "", label: "自动跟随私聊对话模型（推荐）", title: `自动跟随对应私聊的 AstrBot 对话模型（推荐 · 默认：${ciDefaultName}）` },
        ],
      },
    ];

    for (const spec of slotSpecs) {
      const sel = $(spec.id);
      if (!sel) continue;
      const cfgVal = String(getNested(state.config, spec.cfgPath, "") || "");
      const preserveCurrent = !forceFromConfig
        && sel.dataset.hydrated === "1"
        && (spec.inSettingsForm ? state.settingsDirty : sel.dataset.userEdited === "1");
      const currentVal = preserveCurrent ? sel.value : cfgVal;

      sel.innerHTML = "";
      for (const d of spec.defaults) {
        const opt = document.createElement("option");
        opt.value = d.value;
        opt.textContent = d.label;
        if (d.title) opt.title = d.title;
        sel.appendChild(opt);
      }
      for (const p of providers) {
        const opt = document.createElement("option");
        opt.value = p.id;
        const base = formatProviderLabel(p) || "未命名模型";
        opt.textContent = p.is_active ? `${base} · 当前对话` : base;
        sel.appendChild(opt);
      }
      if (currentVal && ![...sel.options].some((o) => o.value === currentVal)) {
        const extra = document.createElement("option");
        extra.value = currentVal;
        extra.textContent = currentVal === "__chat__" ? "跟随当前对话模型" : currentVal;
        extra.title = currentVal === "__chat__" ? `跟随当前对话模型（${activeChatLabel}）` : currentVal;
        sel.appendChild(extra);
      }
      sel.value = currentVal;
      sel.dataset.hydrated = "1";
    }

    const ciHint = $("ci-reply-provider-hint");
    if (ciHint) {
      const ciSelVal = String($("ci-reply-provider")?.value || "").trim();
      if (ciSelVal) {
        ciHint.textContent = `当前已手动指定评论区回复模型：${resolveProviderDisplayName(ciSelVal)}（所有评论回复统一使用该模型）。`;
      } else {
        ciHint.textContent = `当前留空：已绑定熟人将自动沿用其对应私聊的 AstrBot 对话模型，未绑定网友默认使用 ${ciDefaultName}，不再拿识图或后台模型硬回。`;
      }
    }
    updateBiliReplyProviderHint($("cfg-bili-reply-provider")?.value || "");
  }

  function updateBiliReplyProviderHint(selectedId) {
    const hint = $("cfg-bili-reply-provider-hint");
    if (!hint) return;
    const ciDefaultName = resolveCommentDefaultProviderLabel();
    const picked = String(selectedId || "").trim();
    if (picked) {
      hint.textContent = `已手动指定 B 站评论区回复模型：${resolveProviderDisplayName(picked)}（与「03 口味、待看与 @ 互动」双向同步）。`;
    } else {
      hint.textContent = `留空最省心：已绑定熟人自动沿用对应私聊的 AstrBot 对话模型，未绑定网友默认使用 ${ciDefaultName}；与「03 口味、待看与 @ 互动」双向同步。`;
    }
  }

  function syncWatchlistBadges(pendingCount) {
    const cnt = Math.max(0, Number(pendingCount || 0));
    state.watchlistPendingCount = cnt;
    const kpiVal = $("kpi-watchlist-val");
    if (kpiVal) kpiVal.textContent = `${cnt} 条待看`;
    const tabCount = $("watchlist-tab-count");
    if (tabCount) {
      tabCount.textContent = String(cnt);
      tabCount.hidden = cnt <= 0;
    }
  }

  async function loadWatchlist(silent = false) {
    const listEl = $("watchlist-list");
    if (!silent && listEl) {
      listEl.innerHTML = `<div class="empty-state">正在读取待看备忘录…</div>`;
    }
    try {
      const data = await apiGet("watchlist", { state: state.watchlistFilter, limit: 50 });
      state.watchlist = Array.isArray(data?.items) ? data.items : [];
      if (typeof data?.pending_count === "number") {
        syncWatchlistBadges(data.pending_count);
      }
      renderWatchlist();
    } catch (err) {
      if (listEl) {
        listEl.innerHTML = `<div class="empty-state">${escapeHtml(err.message || "暂时无法读取待看备忘录")}</div>`;
      }
    }
  }

  function renderWatchlist() {
    const listEl = $("watchlist-list");
    const countHint = $("watchlist-count-hint");
    if (!listEl) return;

    const items = Array.isArray(state.watchlist) ? state.watchlist : [];
    if (countHint) {
      countHint.textContent = state.watchlistFilter === "pending"
        ? `当前共 ${items.length} 条待看（最多保留 20 条，3 天后自动过期）`
        : `共显示 ${items.length} 条记录（其中 ${state.watchlistPendingCount} 条待看）`;
    }

    if (items.length === 0) {
      listEl.innerHTML = `<div class="empty-state">${
        state.watchlistFilter === "pending"
          ? "待看备忘录还是空的——粘贴一条 B 站/抖音链接，或写个主题让她下次空闲时先看吧"
          : "还没有待看备忘录记录"
      }</div>`;
      return;
    }

    listEl.innerHTML = items.map((item) => {
      const plat = item.platform === "douyin" ? "douyin" : "bilibili";
      const tagCls = plat === "douyin" ? "tag-douyin" : "tag-bilibili";
      const stBadge = labelWatchlistState(item.state);
      const displayTitle = item.title_hint || item.target_ref || "未命名推荐";
      const showSubRef = Boolean(item.title_hint && item.target_ref && item.title_hint !== item.target_ref);
      const canTryWatch = Boolean(detectUrlPlatform(item.target_ref) || /^https?:\/\//i.test(String(item.target_ref || "")));
      const createdText = formatRelativeTime(item.created_at);
      const remSec = item.expires_at ? Math.max(0, Number(item.expires_at) - Math.floor(Date.now() / 1000)) : 0;
      const expireHint = item.state === "pending" && remSec > 0
        ? `约 ${Math.max(1, Math.ceil(remSec / 3600))} 小时后过期`
        : createdText;

      return `
        <article class="watchlist-item">
          <div class="watchlist-item-head">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span class="platform-tag ${tagCls}">${escapeHtml(labelPlatform(plat))}</span>
              <span class="status-pill ${stBadge.cls}">${escapeHtml(stBadge.text)}</span>
            </div>
            <span class="muted-text text-xs">${escapeHtml(item.recommender || "推荐")}</span>
          </div>
          <div class="watchlist-item-title">${escapeHtml(displayTitle)}</div>
          ${showSubRef ? `<div class="muted-text text-xs" style="word-break:break-all">${escapeHtml(item.target_ref)}</div>` : ""}
          ${item.note ? `<div class="watchlist-item-note">留言：${escapeHtml(item.note)}</div>` : ""}
          <div class="watchlist-item-foot">
            <span>${escapeHtml(expireHint || createdText)}</span>
            <span class="history-item-actions">
              ${canTryWatch ? `<button type="button" class="btn btn-ghost btn-xs" data-watch-target="${escapeHtml(item.target_ref)}">去试看</button>` : ""}
              <button type="button" class="btn btn-danger btn-xs" data-delete-watchlist-id="${escapeHtml(String(item.id))}">移除</button>
            </span>
          </div>
        </article>
      `;
    }).join("");
  }

  async function handleAddWatchlist() {
    const targetInput = $("watchlist-target-input");
    const noteInput = $("watchlist-note-input");
    const btn = $("btn-watchlist-add");
    const target = String(targetInput?.value || "").trim();
    const note = String(noteInput?.value || "").trim();
    if (!target) {
      showToast("请先输入想让她看的视频链接、BV 号或主题", "warning");
      return;
    }

    if (btn) btn.disabled = true;
    try {
      await apiPost("watchlist/add", { target, note });
      if (targetInput) targetInput.value = "";
      if (noteInput) noteInput.value = "";
      showToast("已加入待看备忘录，下次空闲刷片会优先看它", "success");
      await loadWatchlist(true);
    } catch (err) {
      showToast(err.message || "添加待看条目失败", "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function handleDeleteWatchlist(itemId) {
    const id = Number(itemId);
    if (!Number.isFinite(id) || id <= 0) return;
    try {
      await apiPost("watchlist/delete", { id });
      showToast("已从待看备忘录移除", "info", 2000);
      await loadWatchlist(true);
    } catch (err) {
      showToast(err.message || "移除待看条目失败", "error");
    }
  }

  async function loadTaste(silent = false) {
    const summaryBar = $("taste-summary-bar");
    if (!silent && summaryBar) {
      summaryBar.textContent = "正在读取近 7 天刷片口味画像…";
    }
    try {
      const data = await apiGet("taste", { days: 7 });
      state.taste = data || null;
      renderTaste();
      if (state.activeTab === "wizard") {
        renderWizardIdentityCard();
        renderWizardPersonaStrip();
      }
    } catch (err) {
      if (summaryBar) {
        summaryBar.textContent = err.message || "暂时无法读取口味画像";
      }
    }
    loadInterestProfile(silent).catch(() => {});
  }

  function normalizeInterestProfileShape(raw) {
    const src = raw && typeof raw === "object" ? raw : {};
    const normList = (arr) => (Array.isArray(arr) ? arr : [])
      .map((item) => {
        if (typeof item === "string") {
          const topic = item.trim();
          return topic ? { topic, source: "manual", evidence: "" } : null;
        }
        if (item && typeof item === "object") {
          const topic = String(item.topic || "").trim();
          if (!topic) return null;
          return {
            topic,
            source: String(item.source || "manual").trim() || "manual",
            evidence: String(item.evidence || "").trim(),
          };
        }
        return null;
      })
      .filter(Boolean);
    return {
      interests: normList(src.interests),
      dislikes: normList(src.dislikes),
      explore_seeds: normList(src.explore_seeds),
      persona_name: String(src.persona_name || "").trim(),
      updated_at: Number(src.updated_at || 0),
    };
  }

  async function loadInterestProfile(silent = false) {
    try {
      const data = await apiGet("taste/profile");
      state.interestProfile = normalizeInterestProfileShape(data?.profile);
      state.interestPromptPreview = String(data?.prompt_preview || "").trim();
      renderInterestProfile();
    } catch (err) {
      if (!silent) {
        showToast(err.message || "读取可编辑人设兴趣画像失败", "warning");
      }
    }
  }

  function renderInterestProfile() {
    const prof = normalizeInterestProfileShape(state.interestProfile);
    state.interestProfile = prof;
    const total = prof.interests.length + prof.dislikes.length + prof.explore_seeds.length;
    const badge = $("interest-profile-count");
    if (badge) {
      badge.textContent = `${total} 条规则`;
      badge.className = total > 0 ? "mini-badge is-running" : "mini-badge";
    }
    const previewEl = $("interest-profile-preview");
    if (previewEl) {
      if (state.interestPromptPreview) {
        previewEl.hidden = false;
        previewEl.textContent = `当前注入挑片/打分提示词预览：${state.interestPromptPreview}`;
      } else if (total > 0) {
        const segs = [];
        if (prof.interests.length) segs.push(`多留意：${prof.interests.map((x) => x.topic).join("、")}`);
        if (prof.dislikes.length) segs.push(`少看：${prof.dislikes.map((x) => x.topic).join("、")}`);
        if (prof.explore_seeds.length) segs.push(`探索种子：${prof.explore_seeds.map((x) => x.topic).join("、")}`);
        previewEl.hidden = false;
        previewEl.textContent = `当前注入挑片/打分提示词预览：${segs.join("；")}`;
      } else {
        previewEl.hidden = true;
        previewEl.textContent = "";
      }
    }

    const emptyCopy = {
      interests: "还没有偏爱题材，可手动添加或点上方从人设生成草案",
      dislikes: "还没有避雷题材（软降权，不会粗暴一刀切）",
      explore_seeds: "还没有探索种子，可填几个想尝试的新方向",
    };

    ["interests", "dislikes", "explore_seeds"].forEach((bucket) => {
      const listEl = $(`interest-list-${bucket}`);
      if (!listEl) return;
      const items = prof[bucket] || [];
      if (items.length === 0) {
        listEl.innerHTML = `<div class="muted-text text-xs">${escapeHtml(emptyCopy[bucket])}</div>`;
        return;
      }
      listEl.innerHTML = items.map((entry, idx) => {
        const srcLabel = entry.source === "persona_draft" ? "人设草案" : "手写";
        return `
          <div class="interest-entry-item">
            <div class="interest-entry-copy">
              <div class="interest-entry-topic">
                <span>${escapeHtml(entry.topic)}</span>
                <span class="interest-entry-source">${escapeHtml(srcLabel)}</span>
              </div>
              ${entry.evidence ? `<div class="interest-entry-evidence">${escapeHtml(entry.evidence)}</div>` : ""}
            </div>
            <button type="button" class="btn btn-ghost btn-xs" data-remove-interest-bucket="${escapeHtml(bucket)}" data-remove-interest-idx="${idx}" aria-label="移除条目">移除</button>
          </div>
        `;
      }).join("");
    });

    renderInterestDraftPanel();
  }

  function renderInterestDraftPanel() {
    const panel = $("interest-draft-panel");
    const listEl = $("interest-draft-list");
    if (!panel || !listEl) return;
    const draft = state.interestDraft;
    if (!draft) {
      panel.hidden = true;
      listEl.innerHTML = "";
      return;
    }
    const bucketLabels = [
      ["interests", "多留意（喜欢）", "pill-success"],
      ["dislikes", "少看（避雷）", "pill-danger"],
      ["explore_seeds", "探索种子", "pill-info"],
    ];
    const rows = [];
    for (const [bucket, label, cls] of bucketLabels) {
      const arr = Array.isArray(draft[bucket]) ? draft[bucket] : [];
      arr.forEach((entry, idx) => {
        const topic = String(entry?.topic || "").trim();
        if (!topic) return;
        const evidence = String(entry?.evidence || "").trim();
        rows.push(`
          <label class="interest-draft-item">
            <input type="checkbox" checked data-draft-bucket="${escapeHtml(bucket)}" data-draft-idx="${idx}">
            <div class="interest-entry-copy">
              <div class="interest-entry-topic">
                <span class="status-pill ${cls}">${escapeHtml(label)}</span>
                <span>${escapeHtml(topic)}</span>
              </div>
              ${evidence ? `<div class="interest-entry-evidence">人设依据：${escapeHtml(evidence)}</div>` : ""}
            </div>
          </label>
        `);
      });
    }
    if (rows.length === 0) {
      panel.hidden = true;
      listEl.innerHTML = "";
      return;
    }
    panel.hidden = false;
    listEl.innerHTML = rows.join("");
  }

  function handleAddInterestEntry(bucket) {
    if (!["interests", "dislikes", "explore_seeds"].includes(bucket)) return;
    const topicInput = $(`interest-input-${bucket}`);
    const evInput = $(`interest-evidence-${bucket}`);
    const topic = String(topicInput?.value || "").trim();
    const evidence = String(evInput?.value || "").trim();
    if (!topic) {
      showToast("请先输入想添加的题材或风格关键词", "warning");
      return;
    }
    const arr = state.interestProfile[bucket] || (state.interestProfile[bucket] = []);
    const exists = arr.some((e) => String(e.topic || "").trim().toLowerCase() === topic.toLowerCase());
    if (exists) {
      showToast(`「${topic}」已在列表中`, "info");
      return;
    }
    arr.push({ topic, source: "manual", evidence });
    if (topicInput) topicInput.value = "";
    if (evInput) evInput.value = "";
    state.interestPromptPreview = "";
    renderInterestProfile();
    showToast(`已添加「${topic}」，记得点击「保存兴趣画像」生效`, "info", 2200);
  }

  function handleRemoveInterestEntry(bucket, idx) {
    const arr = state.interestProfile?.[bucket];
    if (!Array.isArray(arr) || idx < 0 || idx >= arr.length) return;
    const removed = arr.splice(idx, 1)[0];
    state.interestPromptPreview = "";
    renderInterestProfile();
    if (removed?.topic) {
      showToast(`已移除「${removed.topic}」（保存后生效）`, "info", 2000);
    }
  }

  async function handleSaveInterestProfile() {
    const btn = $("btn-save-interest-profile");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "保存中…";
    }
    try {
      const payload = {
        mode: "replace",
        interests: state.interestProfile.interests || [],
        dislikes: state.interestProfile.dislikes || [],
        explore_seeds: state.interestProfile.explore_seeds || [],
        persona_name: state.interestProfile.persona_name || state.taste?.active_persona_taste?.persona_name || "",
      };
      const data = await apiPost("taste/profile", payload);
      state.interestProfile = normalizeInterestProfileShape(data?.profile);
      state.interestPromptPreview = String(data?.prompt_preview || "").trim();
      renderInterestProfile();
      showToast("可编辑人设兴趣画像已保存（软调序实时生效）", "success");
    } catch (err) {
      showToast(err.message || "保存人设兴趣画像失败", "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "保存兴趣画像";
      }
    }
  }

  async function handleDraftInterestProfile() {
    const btn = $("btn-draft-interest-profile");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "正在分析人设…";
    }
    try {
      const data = await apiPost("taste/profile/draft", {}, 45000);
      state.interestDraft = data?.draft || null;
      if (data?.persona_name) {
        state.interestProfile.persona_name = String(data.persona_name);
      }
      renderInterestDraftPanel();
      showToast(`已生成 ${Number(data?.count || 0)} 条候选兴趣草案，请勾选后追加`, "success");
    } catch (err) {
      showToast(err.message || "从当前人设生成草案失败", "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "从当前人设生成草案";
      }
    }
  }

  async function handleApplyInterestDraft() {
    const draft = state.interestDraft;
    const listEl = $("interest-draft-list");
    if (!draft || !listEl) return;
    const selected = { interests: [], dislikes: [], explore_seeds: [] };
    listEl.querySelectorAll('input[type="checkbox"]:checked').forEach((cb) => {
      const bucket = cb.dataset.draftBucket || "";
      const idx = parseInt(cb.dataset.draftIdx || "-1", 10);
      const arr = Array.isArray(draft[bucket]) ? draft[bucket] : [];
      if (selected[bucket] && idx >= 0 && idx < arr.length) {
        selected[bucket].push(arr[idx]);
      }
    });
    const pickedTotal = selected.interests.length + selected.dislikes.length + selected.explore_seeds.length;
    if (pickedTotal === 0) {
      showToast("请至少勾选一条候选草案", "warning");
      return;
    }
    const btn = $("btn-apply-interest-draft");
    if (btn) btn.disabled = true;
    try {
      const data = await apiPost("taste/profile", {
        mode: "merge",
        interests: selected.interests,
        dislikes: selected.dislikes,
        explore_seeds: selected.explore_seeds,
        persona_name: state.interestProfile.persona_name || state.taste?.active_persona_taste?.persona_name || "",
      });
      state.interestProfile = normalizeInterestProfileShape(data?.profile);
      state.interestPromptPreview = String(data?.prompt_preview || "").trim();
      state.interestDraft = null;
      renderInterestProfile();
      showToast(`已追加 ${pickedTotal} 条草案到兴趣画像（原有手写项已完整保留）`, "success");
    } catch (err) {
      showToast(err.message || "追加兴趣草案失败", "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function renderTaste() {
    const data = state.taste || {};
    const personaCallout = $("taste-persona-callout");
    const summaryBar = $("taste-summary-bar");
    const affinityRow = $("taste-affinity-row");
    const labelsRow = $("taste-labels-row");
    const zonesGrid = $("taste-zones-grid");
    const recentWrap = $("taste-recent-wrap");
    const recentList = $("taste-recent-list");
    const skipCount = $("skipped-up-count");
    const skipList = $("skipped-up-list");

    const total = Number(data.total_count || 0);
    const zones = Array.isArray(data.zones) ? data.zones : [];
    const liked = Array.isArray(data.liked) ? data.liked : [];
    const disliked = Array.isArray(data.disliked) ? data.disliked : [];
    const recent = Array.isArray(data.recent_watches)
      ? data.recent_watches
      : (Array.isArray(data.recent_items) ? data.recent_items : []);
    const skipped = Array.isArray(data.skipped_ups) ? data.skipped_ups : [];
    const personaTaste = data.active_persona_taste && typeof data.active_persona_taste === "object"
      ? data.active_persona_taste
      : {};
    const affCounts = data.affinity_counts && typeof data.affinity_counts === "object"
      ? data.affinity_counts
      : {};
    const alignedCount = Number(data.persona_aligned_count || 0);

    if (personaCallout) {
      const pName = String(personaTaste.persona_name || "").trim();
      const pText = String(personaTaste.profile_text || "").trim();
      if (pName || pText) {
        const displayText = pText.length > 220 ? `${pText.slice(0, 220)}…` : pText;
        personaCallout.hidden = false;
        personaCallout.innerHTML = `
          <div class="persona-taste-head">
            <span class="persona-taste-title">
              <span>当前生效人格偏好</span>
              ${pName ? `<span class="mini-badge is-running">${escapeHtml(pName)}</span>` : ""}
            </span>
            ${alignedCount > 0 ? `<span class="chip tabular">已按人格评估 ${alignedCount} 条</span>` : ""}
          </div>
          ${displayText ? `<div class="persona-taste-body">${escapeHtml(displayText)}</div>` : ""}
        `;
      } else {
        personaCallout.hidden = true;
        personaCallout.innerHTML = "";
      }
    }

    if (summaryBar) {
      summaryBar.textContent = data.summary_text || (
        total > 0
          ? `近 ${Number(data.days || 7)} 天共记录了 ${total} 条观看作品。`
          : "近 7 天暂无带评分的刷片记录——等她看过几条视频后，这里会自动长出分区偏好与打分画像。"
      );
    }

    if (affinityRow) {
      const affOrder = [
        ["love", "超爱", "is-love"],
        ["like", "喜欢", "is-like"],
        ["neutral", "一般", "is-neutral"],
        ["dislike", "不感冒", "is-dislike"],
      ];
      const pills = affOrder
        .filter(([k]) => Number(affCounts[k] || 0) > 0)
        .map(([k, label, cls]) => `<span class="affinity-pill ${cls}">${label} · ${Number(affCounts[k])}</span>`);
      affinityRow.hidden = pills.length === 0;
      affinityRow.innerHTML = pills.length > 0
        ? `<span class="muted-text text-xs">人格好感分布：</span>${pills.join("")}`
        : "";
    }

    if (labelsRow) {
      const chips = [];
      for (const z of liked) {
        chips.push(`<span class="status-pill pill-success">偏爱 · ${escapeHtml(z)}</span>`);
      }
      for (const z of disliked) {
        chips.push(`<span class="status-pill pill-warning">兴致偏低 · ${escapeHtml(z)}</span>`);
      }
      labelsRow.hidden = chips.length === 0;
      labelsRow.innerHTML = chips.join("");
    }

    if (zonesGrid) {
      if (zones.length === 0) {
        zonesGrid.innerHTML = `<div class="empty-state">还没有分区口味统计数据</div>`;
      } else {
        zonesGrid.innerHTML = zones.map((z) => {
          const hasScore = z.avg_score !== null && z.avg_score !== undefined && Number.isFinite(Number(z.avg_score));
          const avg = hasScore ? Number(z.avg_score) : 0;
          const pct = hasScore ? Math.max(4, Math.min(100, Math.round((avg / 10) * 100))) : 0;
          const sCls = hasScore ? scoreClass(avg) : "is-mid";
          return `
            <div class="zone-score-card">
              <div class="zone-score-head">
                <span class="zone-name">${escapeHtml(z.tname || "未分区")}</span>
                <span class="score-pill ${sCls}">${hasScore ? `${avg.toFixed(1)} 分` : "暂无评分"}</span>
              </div>
              <div class="meter-track"><div class="meter-fill ${sCls === "is-high" ? "meter-emerald" : "meter-primary"}" style="width: ${pct}%"></div></div>
              <div class="muted-text text-xs tabular">近 ${Number(data.days || 7)} 天看过 ${Number(z.count || 0)} 条</div>
            </div>
          `;
        }).join("");
      }
    }

    if (recentWrap && recentList) {
      if (recent.length === 0) {
        recentWrap.hidden = true;
        recentList.innerHTML = "";
      } else {
        recentWrap.hidden = false;
        recentList.innerHTML = recent.slice(0, 10).map((item) => {
          const plat = item.platform === "douyin" ? "douyin" : "bilibili";
          const tagCls = plat === "douyin" ? "tag-douyin" : "tag-bilibili";
          const hasScore = item.self_score !== null && item.self_score !== undefined && Number.isFinite(Number(item.self_score));
          const scoreNum = hasScore ? Number(item.self_score) : 0;
          const affBadge = renderPersonaAffinityBadge(item.persona_affinity);
          return `
            <div class="scored-watch-item">
              <div class="watchlist-item-head">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                  <span class="platform-tag ${tagCls}">${escapeHtml(labelPlatform(plat))}</span>
                  ${item.tname ? `<span class="chip">${escapeHtml(item.tname)}</span>` : ""}
                  ${affBadge}
                </div>
                ${hasScore ? `<span class="score-pill ${scoreClass(scoreNum)}">${scoreNum.toFixed(1)} / 10</span>` : ""}
              </div>
              <div class="watchlist-item-title">${escapeHtml(item.title || item.media_key || "视频作品")}</div>
              ${item.taste_reason ? `<div class="history-taste-reason">偏好理由：${escapeHtml(item.taste_reason)}</div>` : ""}
              <div class="muted-text text-xs">${item.up_name ? `创作者：${escapeHtml(item.up_name)} · ` : ""}${escapeHtml(formatRelativeTime(item.watched_at))}</div>
            </div>
          `;
        }).join("");
      }
    }

    if (skipCount) {
      skipCount.textContent = `${skipped.length} 位`;
    }
    if (skipList) {
      if (skipped.length === 0) {
        skipList.innerHTML = `<div class="empty-state">目前没有被自动暂避的创作者</div>`;
      } else {
        skipList.innerHTML = skipped.map((u) => {
          const rem = Number(u.remaining_days || 0);
          const remLabel = rem > 0 ? `约 ${Math.ceil(rem)} 天后解除` : "即将解除";
          const avgTxt = u.avg_score !== null && u.avg_score !== undefined ? `均分 ${Number(u.avg_score).toFixed(1)}` : "";
          return `
            <div class="skipped-up-card">
              <div>
                <div class="watchlist-item-title">${escapeHtml(u.up_name || "创作者")}</div>
                <div class="muted-text text-xs">自刷 ${Number(u.count || 0)} 条${avgTxt ? ` · ${escapeHtml(avgTxt)}` : ""}</div>
              </div>
              <span class="status-pill pill-warning">${escapeHtml(remLabel)}</span>
            </div>
          `;
        }).join("");
      }
    }
  }

  function populateCommentInteractForm() {
    const ciCfg = (state.config && state.config.comment_interact) || {};
    const st = state.commentInteract.status || state.status?.comment_interact || {};
    const enabled = Boolean(ciCfg.enabled !== undefined ? ciCfg.enabled : st.enabled);

    const toggleEl = $("toggle-ci-enabled");
    if (toggleEl) toggleEl.checked = enabled;

    const pill = $("ci-enabled-pill");
    if (pill) {
      pill.textContent = enabled ? (st.running ? "运行中" : "已开启") : "未开启";
      pill.className = `status-pill ${enabled ? "pill-success" : "pill-neutral"}`;
    }

    const limit = Number(ciCfg.daily_reply_limit ?? st.daily_reply_limit ?? state.commentInteract.daily_reply_limit ?? 10);
    const today = Number(state.commentInteract.today_replies ?? st.today_replies ?? 0);
    const quotaBadge = $("ci-quota-badge");
    if (quotaBadge) {
      quotaBadge.textContent = `今日回复 ${today} / ${formatCapDisplay(limit)}`;
      quotaBadge.className = limit > 0 && today >= limit ? "mini-badge is-warn" : "mini-badge";
    }

    const scopeEl = $("ci-reply-scope");
    if (scopeEl) scopeEl.value = String(ciCfg.reply_scope || st.reply_scope || "all");
    const ownerEl = $("ci-owner-mid");
    if (ownerEl) ownerEl.value = String(ciCfg.owner_mid || "");
    const limitEl = $("ci-daily-limit");
    if (limitEl) limitEl.value = String(limit);
    const wlEl = $("ci-whitelist-mids");
    if (wlEl) {
      const wl = Array.isArray(ciCfg.whitelist_mids) ? ciCfg.whitelist_mids : [];
      wlEl.value = wl.join(", ");
    }
    const pollEl = $("ci-poll-interval");
    if (pollEl) pollEl.value = String(Number(ciCfg.poll_interval_minutes ?? st.poll_interval_minutes ?? 15));
    const atEl = $("ci-handle-at");
    if (atEl) atEl.checked = ciCfg.handle_at !== false;
    const repEl = $("ci-handle-reply");
    if (repEl) repEl.checked = ciCfg.handle_reply !== false;
    const watchEl = $("ci-watch-before");
    if (watchEl) watchEl.checked = ciCfg.watch_video_before_reply !== false;
    const recEl = $("ci-record-companion");
    if (recEl) recEl.checked = ciCfg.record_to_companion !== false;

    populateSmartLlmSlotSelects(false);
    renderCommentInteractDouyinStatus();
  }

  function renderCommentInteractDouyinStatus() {
    const bar = $("ci-douyin-bar");
    if (!bar) return;
    const dySt = state.commentInteract.douyin;
    if (!dySt || typeof dySt !== "object") {
      bar.hidden = true;
      return;
    }
    bar.hidden = false;
    const ciCfg = (state.config && state.config.comment_interact) || {};
    const enabled = Boolean(dySt.enabled !== undefined ? dySt.enabled : ciCfg.douyin_enabled);
    const running = Boolean(dySt.running);
    const pill = $("ci-dy-enabled-pill");
    if (pill) {
      pill.textContent = enabled ? (running ? "运行中" : "已开启") : "未开启";
      pill.className = `status-pill ${enabled ? "pill-success" : "pill-neutral"}`;
    }
    const dyLimit = Number(dySt.daily_reply_limit ?? ciCfg.douyin_daily_reply_limit ?? 3);
    const dyToday = Number(dySt.today_replies ?? 0);
    const badge = $("ci-dy-quota-badge");
    if (badge) {
      badge.textContent = `今日回复 ${dyToday} / ${formatCapDisplay(dyLimit)}`;
      badge.className = dyLimit > 0 && dyToday >= dyLimit ? "mini-badge is-warn" : "mini-badge";
    }
    const hintEl = $("ci-dy-scope-hint");
    if (hintEl) {
      const scope = String(dySt.reply_scope || ciCfg.douyin_reply_scope || "owner_only");
      const scopeText = scope === "whitelist" ? "仅回复白名单好友" : "仅回复主人";
      const ownerConfigured = Boolean(String(dySt.owner_id ?? ciCfg.douyin_owner_id ?? "").trim());
      const recentCount = Array.isArray(dySt.recent_interactions) ? dySt.recent_interactions.length : 0;
      const parts = [
        `范围：${scopeText}`,
        ownerConfigured ? "已配主人标识" : "尚未填主人标识",
        recentCount > 0 ? `近期记录 ${recentCount} 条` : "复用 B 站看片/联网/门禁设置",
      ];
      hintEl.textContent = parts.join(" · ");
    }
  }

  function renderCommentInteractBindings() {
    const targetSel = $("ci-bind-target");
    const targetHint = $("ci-bind-target-hint");
    const countEl = $("ci-bindings-count");
    const listEl = $("ci-bindings-list");

    const targets = Array.isArray(state.commentInteract.companion_targets) && state.commentInteract.companion_targets.length > 0
      ? state.commentInteract.companion_targets
      : (Array.isArray(state.friends.companion_targets) ? state.friends.companion_targets : []);
    const bindings = Array.isArray(state.commentInteract.bindings) ? state.commentInteract.bindings : [];

    if (targetSel) {
      const prevVal = targetSel.value;
      targetSel.innerHTML = "";
      const ph = document.createElement("option");
      ph.value = "";
      ph.textContent = targets.length > 0
        ? "选择对应的陪伴私聊对象…"
        : "暂未检测到已配对的陪伴私聊对象";
      targetSel.appendChild(ph);
      for (const t of targets) {
        const val = String(t.umo || t.id || "").trim();
        if (!val) continue;
        const opt = document.createElement("option");
        opt.value = val;
        opt.textContent = formatCompanionTargetOptionLabel(t);
        targetSel.appendChild(opt);
      }
      if (prevVal && [...targetSel.options].some((o) => o.value === prevVal)) {
        targetSel.value = prevVal;
      }
    }

    if (targetHint) {
      if (targets.length === 0) {
        targetHint.hidden = false;
        targetHint.textContent = "暂未检测到已配对的陪伴私聊对象；在陪伴插件完成好友私聊配对后，点「刷新记录」即可在下拉框中点选绑定。";
      } else {
        targetHint.hidden = true;
        targetHint.textContent = "";
      }
    }

    if (countEl) {
      countEl.textContent = `已绑定 ${bindings.length} 位`;
      countEl.className = bindings.length > 0 ? "mini-badge is-running" : "mini-badge";
    }

    if (!listEl) return;
    if (bindings.length === 0) {
      listEl.innerHTML = `<div class="empty-state">尚未绑定 B 站与陪伴私聊对应关系——添加后，对方在 B 站 @ 她时会自动认出熟人并沿用私聊记忆</div>`;
      return;
    }

    listEl.innerHTML = bindings.map((b) => {
      const mid = String(b.bili_mid || "").trim();
      const targetLabel = String(b.resolved_label || b.user_label || b.companion_user_id || "陪伴好友").trim();
      const biliName = String(b.bili_name || "").trim();
      const roleName = String(b.resolved_role || "").trim();
      const provName = String((b.resolved_provider_id ? resolveProviderDisplayName(b.resolved_provider_id) : "") || b.resolved_provider_name || "").trim();
      const note = String(b.note || "").trim();
      return `
        <div class="ci-binding-row">
          <div class="ci-binding-main">
            <div class="ci-binding-pair">
              <span class="platform-tag tag-bilibili">B站 UID ${escapeHtml(mid)}</span>
              ${biliName ? `<span class="muted-text text-xs">（${escapeHtml(biliName)}）</span>` : ""}
              <span class="ci-binding-arrow" aria-hidden="true">↔</span>
              <span>${escapeHtml(targetLabel)}</span>
            </div>
            <div class="ci-binding-meta">
              ${roleName ? `<span class="ci-companion-badge">沿用角色：${escapeHtml(roleName)}</span>` : `<span class="ci-companion-badge">已连接陪伴私聊</span>`}
              ${provName ? `<span class="ci-model-badge">回复模型：${escapeHtml(provName)}</span>` : ""}
              ${note ? `<span class="chip">${escapeHtml(note)}</span>` : ""}
            </div>
          </div>
          <button type="button" class="btn btn-danger btn-xs" data-unbind-mid="${escapeHtml(mid)}">解绑</button>
        </div>
      `;
    }).join("");
  }

  async function handleAddBinding() {
    const midInput = $("ci-bind-mid");
    const targetSel = $("ci-bind-target");
    const labelInput = $("ci-bind-label");
    const btn = $("btn-ci-bind-add");

    const rawMid = String(midInput?.value || "").trim();
    const biliMid = normalizeBiliMidClient(rawMid);
    if (!biliMid) {
      showToast("请输入有效的 B 站数字 UID 或个人空间链接（如 https://space.bilibili.com/12345）", "warning");
      return;
    }

    const targetVal = String(targetSel?.value || "").trim();
    if (!targetVal) {
      showToast("请先从下拉框选择对应的陪伴私聊对象", "warning");
      return;
    }

    const targets = Array.isArray(state.commentInteract.companion_targets) && state.commentInteract.companion_targets.length > 0
      ? state.commentInteract.companion_targets
      : (Array.isArray(state.friends.companion_targets) ? state.friends.companion_targets : []);
    const matched = targets.find((t) => String(t.umo || "") === targetVal || String(t.id || "") === targetVal);

    const customLabel = String(labelInput?.value || "").trim();
    const existing = Array.isArray(state.commentInteract.bindings) ? state.commentInteract.bindings : [];
    const nextList = [];
    let replaced = false;
    for (const b of existing) {
      if (String(b.bili_mid || "").trim() === biliMid) {
        nextList.push({
          bili_mid: biliMid,
          companion_umo: matched?.umo || (targetVal.includes(":") ? targetVal : ""),
          companion_user_id: matched?.id || (!targetVal.includes(":") ? targetVal : ""),
          user_label: customLabel || matched?.call_name || matched?.display_name || b.user_label || "",
          bili_name: b.bili_name || "",
          note: b.note || "",
        });
        replaced = true;
      } else {
        nextList.push({
          bili_mid: b.bili_mid,
          companion_umo: b.companion_umo || "",
          companion_user_id: b.companion_user_id || "",
          user_label: b.user_label || "",
          bili_name: b.bili_name || "",
          note: b.note || "",
        });
      }
    }
    if (!replaced) {
      nextList.push({
        bili_mid: biliMid,
        companion_umo: matched?.umo || (targetVal.includes(":") ? targetVal : ""),
        companion_user_id: matched?.id || (!targetVal.includes(":") ? targetVal : ""),
        user_label: customLabel || matched?.call_name || matched?.display_name || "",
        bili_name: "",
        note: "",
      });
    }

    if (btn) btn.disabled = true;
    try {
      const patch = { comment_interact: { whitelist_bindings: nextList } };
      const res = await apiPost("config", patch);
      if (res?.config) {
        applyQuickConfigResponse(patch, res.config, { refreshForm: false });
      }
      if (midInput) midInput.value = "";
      if (labelInput) labelInput.value = "";
      showToast(replaced ? `已更新 B 站 UID ${biliMid} 的私聊绑定` : `已绑定 B 站 UID ${biliMid} 并自动加入白名单`, "success");
      await loadCommentInteract(true);
    } catch (err) {
      showToast(err.message || "保存绑定关系失败", "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function handleRemoveBinding(biliMid) {
    const mid = String(biliMid || "").trim();
    if (!mid) return;
    const existing = Array.isArray(state.commentInteract.bindings) ? state.commentInteract.bindings : [];
    const nextList = existing
      .filter((b) => String(b.bili_mid || "").trim() !== mid)
      .map((b) => ({
        bili_mid: b.bili_mid,
        companion_umo: b.companion_umo || "",
        companion_user_id: b.companion_user_id || "",
        user_label: b.user_label || "",
        bili_name: b.bili_name || "",
        note: b.note || "",
      }));

    try {
      const patch = { comment_interact: { whitelist_bindings: nextList } };
      const res = await apiPost("config", patch);
      if (res?.config) {
        applyQuickConfigResponse(patch, res.config, { refreshForm: false });
      }
      showToast(`已解除 B 站 UID ${mid} 的绑定`, "info", 2200);
      await loadCommentInteract(true);
    } catch (err) {
      showToast(err.message || "解除绑定失败", "error");
    }
  }

  async function loadCommentInteract(silent = false) {
    const listEl = $("ci-history-list");
    if (!silent && listEl) {
      listEl.innerHTML = `<div class="empty-state">正在读取评论区互动记录…</div>`;
    }
    try {
      const data = await apiGet("comment-interact/status", { limit: 25 });
      state.commentInteract = {
        status: data?.status || null,
        interactions: Array.isArray(data?.interactions) ? data.interactions : [],
        recent_verifications: Array.isArray(data?.recent_verifications) ? data.recent_verifications : [],
        today_replies: Number(data?.today_replies ?? 0),
        daily_reply_limit: Number(data?.daily_reply_limit ?? 10),
        bindings: Array.isArray(data?.bindings) ? data.bindings : [],
        companion_targets: Array.isArray(data?.companion_targets) ? data.companion_targets : [],
        resolved_default_provider: data?.resolved_default_provider || null,
        douyin: data?.douyin && typeof data.douyin === "object" ? data.douyin : null,
      };
      populateCommentInteractForm();
      renderCommentInteractDouyinStatus();
      renderCommentInteractBindings();
      renderCommentInteractHistory();
      renderCommentVerifications();
      if (state.activeTab === "wizard") {
        syncWizardStep3FromConfig();
        renderWizardStep4();
      }
    } catch (err) {
      populateCommentInteractForm();
      renderCommentInteractBindings();
      if (listEl) {
        listEl.innerHTML = `<div class="empty-state">${escapeHtml(err.message || "暂时无法读取评论区互动记录")}</div>`;
      }
    }
  }

  function renderCommentInteractHistory() {
    const listEl = $("ci-history-list");
    if (!listEl) return;
    const items = Array.isArray(state.commentInteract.interactions) ? state.commentInteract.interactions : [];
    const batchBtn = $("btn-ci-recheck-all");
    if (batchBtn) {
      const hasBiliReply = items.some((it) => {
        const d = String(it?.decision || "").toLowerCase();
        const plat = String(it?.platform || "").trim().toLowerCase();
        const isDy = plat === "douyin" || (!it?.bvid && String(it?.feed_kind || "").toLowerCase().includes("douyin"));
        return !isDy && (d === "reply" || d === "replied");
      });
      batchBtn.hidden = !hasBiliReply;
      batchBtn.disabled = state.ciRecheckInFlight.has("__all__");
      batchBtn.textContent = state.ciRecheckInFlight.has("__all__") ? "批量复核中…" : "批量复核可见性";
    }
    if (items.length === 0) {
      listEl.innerHTML = `<div class="empty-state">暂时还没有评论区 @ 或回复互动记录</div>`;
      return;
    }

    listEl.innerHTML = items.map((item) => {
      const feedKind = String(item.feed_kind || "").toLowerCase();
      const isAt = feedKind === "at";
      const plat = String(item.platform || "").trim().toLowerCase();
      const isDouyin = plat === "douyin" || (!item.bvid && feedKind.includes("douyin"));
      const isBili = !isDouyin;
      const dec = String(item.decision || "").toLowerCase();
      const isReplied = dec === "replied" || dec === "reply";
      const badge = resolveCommentInteractBadge(item);
      const sender = item.sender_name || item.sender_mid || (isDouyin ? "抖音网友" : "B 站网友");
      const bvid = String(item.bvid || "").trim();
      const boundLabel = String(item.bound_user_label || item.matched_companion_user || "").trim();
      const providerUsed = String(item.provider_used || "").trim();

      const postedRpid = Number(item.posted_rpid || 0);
      const rpidStr = item.rpid !== undefined && item.rpid !== null ? String(item.rpid).trim() : "";
      const stateLabel = formatBiliRemoteState(item.remote_state);
      const checkedAt = Number(item.visibility_checked_at || 0);
      const visDetail = String(item.visibility_detail || "").trim();
      const canRecheck = isBili && isReplied && (postedRpid > 0 || Boolean(rpidStr));
      const busySingle = rpidStr ? state.ciRecheckInFlight.has(rpidStr) : false;

      const metaFacts = [];
      if (postedRpid > 0) metaFacts.push(`<span class="tabular">回复编号 #${escapeHtml(String(postedRpid))}</span>`);
      if (stateLabel) metaFacts.push(`<span>B 站状态：${escapeHtml(stateLabel)}</span>`);
      if (checkedAt > 0) metaFacts.push(`<span>最近核对：${escapeHtml(formatRelativeTime(checkedAt))}</span>`);
      if (visDetail) metaFacts.push(`<span class="ci-visibility-detail">${escapeHtml(visDetail)}</span>`);

      const showMetaBar = isBili && (metaFacts.length > 0 || canRecheck);
      return `
        <article class="ci-history-item${badge.cardCls ? ` ${badge.cardCls}` : ""}">
          <div class="watchlist-item-head">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span class="platform-tag ${isDouyin ? "tag-douyin" : (isAt ? "tag-bilibili" : "tag-sage")}">${isDouyin ? "抖音评论" : (isAt ? "@ 提及" : "评论回复")}</span>
              <span class="status-pill ${badge.cls}">${escapeHtml(badge.text)}</span>
              ${bvid ? `<span class="chip">${escapeHtml(bvid)}</span>` : ""}
              ${boundLabel ? `<span class="ci-companion-badge">已识别陪伴对象：${escapeHtml(boundLabel)}</span>` : ""}
              ${providerUsed ? `<span class="ci-model-badge">模型：${escapeHtml(resolveProviderDisplayName(providerUsed))}</span>` : ""}
            </div>
            <span class="muted-text text-xs">${escapeHtml(formatRelativeTime(item.created_at))}</span>
          </div>
          ${badge.alertText ? `<div class="ci-visibility-alert ${badge.alertCls}">${escapeHtml(badge.alertText)}</div>` : ""}
          <div class="ci-quote-box"><strong>${escapeHtml(sender)}：</strong>${escapeHtml(item.incoming_text || "（无正文）")}</div>
          ${item.reply_text ? `<div class="ci-reply-box"><strong>她的回复：</strong>${escapeHtml(item.reply_text)}</div>` : ""}
          ${item.reason ? `<div class="muted-text text-xs">判断说明：${escapeHtml(item.reason)}</div>` : ""}
          ${showMetaBar ? `
            <div class="ci-visibility-meta">
              <div class="ci-visibility-facts">${metaFacts.join("") || "<span>尚未执行双视角可见性核对</span>"}</div>
              ${canRecheck ? `<button type="button" class="btn btn-ghost btn-xs" data-ci-recheck-rpid="${escapeHtml(rpidStr)}"${busySingle ? " disabled" : ""}>${busySingle ? "核对中…" : "重新核对可见性"}</button>` : ""}
            </div>
          ` : ""}
        </article>
      `;
    }).join("");
  }

  async function handleRecheckCommentVisibility(rpid = "", triggerBtn = null) {
    const cleanRpid = rpid !== undefined && rpid !== null ? String(rpid).trim() : "";
    const lockKey = cleanRpid || "__all__";
    if (state.ciRecheckInFlight.has(lockKey)) return;
    state.ciRecheckInFlight.add(lockKey);
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = cleanRpid ? "核对中…" : "批量复核中…";
    }
    renderCommentInteractHistory();
    try {
      const payload = cleanRpid
        ? { action: "recheck_visibility", rpid: /^\d+$/.test(cleanRpid) ? Number(cleanRpid) : cleanRpid }
        : { action: "recheck_visibility" };
      const res = await apiPost("comment-interact/run", payload, cleanRpid ? 25000 : 35000);
      const updatedList = Array.isArray(res?.updated)
        ? res.updated
        : (res?.interaction ? [res.interaction] : []);
      if (updatedList.length > 0 && Array.isArray(state.commentInteract.interactions)) {
        const byRpid = new Map(updatedList.map((u) => [String(u.rpid), u]));
        state.commentInteract.interactions = state.commentInteract.interactions.map((orig) => (
          byRpid.has(String(orig.rpid)) ? Object.assign({}, orig, byRpid.get(String(orig.rpid))) : orig
        ));
      }
      renderCommentInteractHistory();
      if (cleanRpid) {
        const one = res?.interaction || updatedList[0];
        if (one) {
          const b = resolveCommentInteractBadge(one);
          const stTxt = formatBiliRemoteState(one.remote_state);
          const tone = b.cls === "pill-danger" ? "warning" : (b.cls === "pill-success" ? "success" : "info");
          showToast(`核对完成：${b.text}${stTxt ? `（${stTxt}）` : ""}`, tone, 3600);
        } else {
          showToast("已完成可见性核对", "info", 2400);
        }
      } else {
        const cnt = Number(res?.checked_count ?? updatedList.length);
        showToast(cnt > 0 ? `已完成 ${cnt} 条回复的可见性批量复核` : "暂无可复核的 B 站已回复记录", cnt > 0 ? "success" : "info", 3000);
      }
      await loadCommentInteract(true);
    } catch (err) {
      showToast(extractErrorMessage(err, "重新核对可见性失败，请稍后重试"), "error", 4200);
    } finally {
      state.ciRecheckInFlight.delete(lockKey);
      renderCommentInteractHistory();
    }
  }

  function renderCommentVerifications() {
    const wrap = $("ci-verify-wrap");
    const listEl = $("ci-verify-list");
    if (!wrap || !listEl) return;
    const rows = Array.isArray(state.commentInteract.recent_verifications)
      ? state.commentInteract.recent_verifications
      : [];
    if (rows.length === 0) {
      wrap.hidden = true;
      listEl.innerHTML = "";
      return;
    }
    wrap.hidden = false;
    listEl.innerHTML = rows.slice(0, 12).map((row) => {
      const badge = labelVerifyStatus(row.status);
      const bvid = String(row.bvid || "").trim();
      const rpid = String(row.rpid || "").trim();
      const cp1 = String(row.checkpoint1_status || "").trim();
      const cp2 = String(row.checkpoint2_status || "").trim();
      const cpText = [cp1 ? `35s:${cp1}` : "", cp2 ? `10m:${cp2}` : ""].filter(Boolean).join(" → ");
      return `
        <div class="ci-verify-item">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            <span class="status-pill ${badge.cls}">${escapeHtml(badge.text)}</span>
            ${row.at_verified ? `<span class="mini-badge is-running">真 @ 已确认</span>` : ""}
            ${bvid ? `<span class="chip">${escapeHtml(bvid)}</span>` : ""}
            ${rpid ? `<span class="muted-text text-xs tabular">#${escapeHtml(rpid)}</span>` : ""}
            ${cpText ? `<span class="muted-text text-xs">${escapeHtml(cpText)}</span>` : ""}
          </div>
          <span class="muted-text text-xs">${escapeHtml(row.note || formatRelativeTime(row.updated_at || row.created_at))}</span>
        </div>
      `;
    }).join("");
  }

  async function handleToggleCommentInteract(enable, checkboxEl) {
    if (checkboxEl) checkboxEl.disabled = true;
    try {
      const patch = { comment_interact: { enabled: Boolean(enable) } };
      const res = await apiPost("config", patch);
      if (res?.config) {
        applyQuickConfigResponse(patch, res.config, { refreshForm: false });
      } else {
        setNested(state.config || (state.config = {}), "comment_interact.enabled", Boolean(enable));
      }
      showToast(enable ? "已开启 B 站评论区 @ 互动（受角色状态门禁保护）" : "已关闭 B 站评论区 @ 互动", "success");
      await loadCommentInteract(true);
      await refreshAll(true);
    } catch (err) {
      if (checkboxEl) checkboxEl.checked = !enable;
      showToast(err.message || "切换评论区互动开关失败", "error");
    } finally {
      if (checkboxEl) checkboxEl.disabled = false;
    }
  }

  async function handleSaveCommentInteractConfig() {
    const btn = $("btn-save-ci-config");
    const limitNum = parseInt($("ci-daily-limit")?.value || "10", 10);
    const pollNum = parseInt($("ci-poll-interval")?.value || "15", 10);
    const patch = {
      comment_interact: {
        enabled: Boolean($("toggle-ci-enabled")?.checked),
        reply_scope: $("ci-reply-scope")?.value || "all",
        owner_mid: String($("ci-owner-mid")?.value || "").trim(),
        whitelist_mids: parseListText($("ci-whitelist-mids")?.value || ""),
        reply_provider_id: String($("ci-reply-provider")?.value || "").trim(),
        daily_reply_limit: Number.isFinite(limitNum)
          ? (limitNum < 0 ? -1 : Math.max(1, Math.min(30, limitNum)))
          : 10,
        poll_interval_minutes: Number.isFinite(pollNum) ? Math.max(5, Math.min(120, pollNum)) : 15,
        handle_at: Boolean($("ci-handle-at")?.checked),
        handle_reply: Boolean($("ci-handle-reply")?.checked),
        watch_video_before_reply: Boolean($("ci-watch-before")?.checked),
        record_to_companion: Boolean($("ci-record-companion")?.checked),
      },
    };

    if (btn) btn.disabled = true;
    try {
      const res = await apiPost("config", patch);
      if (res?.config) {
        applyQuickConfigResponse(patch, res.config, { refreshForm: false });
      }
      const replySel = $("ci-reply-provider");
      if (replySel) delete replySel.dataset.userEdited;
      if (!state.settingsDirty) {
        populateSmartLlmSlotSelects(true);
      }
      showToast("B 站评论区 @ 互动配置已保存并生效", "success");
      await loadCommentInteract(true);
    } catch (err) {
      showToast(err.message || "保存评论区互动设置失败", "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function handleDryRunCommentInteract() {
    const btn = $("btn-ci-dry-run");
    const mount = $("ci-run-result");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "演练巡检中…";
    }
    if (mount) {
      mount.hidden = false;
      mount.innerHTML = `<div class="loading-box" style="margin-top:0"><span class="spinner" aria-hidden="true"></span><div><strong>正在演练巡检 B 站评论区 @ / 回复消息…</strong><p class="muted-text text-sm">纯演练模式，绝不会真实发送任何评论</p></div></div>`;
    }
    try {
      const res = await apiPost("comment-interact/run", { respect_role_gate: true, dry_run: true }, 45000);
      const fetched = Number(res?.fetched_count ?? res?.fetched ?? 0);
      const actionable = Number(res?.actionable_count ?? res?.actionable ?? 0);
      const wouldReply = Number(res?.replied_count ?? res?.would_reply ?? res?.replied ?? 0);
      const skipped = Number(res?.skipped_count ?? res?.skipped ?? 0);
      const failed = Number(res?.failed_count ?? res?.failed ?? 0);
      const runStatus = String(res?.status || "ok").toLowerCase();
      const gateObj = res?.gate && typeof res.gate === "object" ? res.gate : null;
      const gateBlocked = runStatus === "deferred_by_role_gate"
        || (gateObj && gateObj.allow_reply === false)
        || res?.gate_allowed === false;
      const isAlertStatus = gateBlocked
        || ["not_logged_in", "daily_cap_reached", "feed_error", "rate_limited", "auth_expired"].includes(runStatus);

      const statusMeta = {
        not_logged_in: {
          title: "演练未执行 · 尚未登录 B 站账号",
          reason: "请先在「01 总览」或「02 引导向导」中扫码登录 B 站账号后再试。",
          toastType: "warning",
          toastMsg: "请先扫码登录 B 站账号",
        },
        daily_cap_reached: {
          title: "今日回复额度已达上限",
          reason: "今天已达到设定的每日回复上限，明天会自动恢复额度。",
          toastType: "warning",
          toastMsg: "今日评论回复额度已用完",
        },
        feed_error: {
          title: "拉取 B 站 @ / 回复消息失败",
          reason: Array.isArray(res?.errors) && res.errors.length > 0
            ? `拉取消息出错：${res.errors.join("；")}`
            : (res?.error || "暂时无法读取 B 站消息列表，请稍后重试或检查登录状态。"),
          toastType: "error",
          toastMsg: "拉取 B 站评论消息失败",
        },
        deferred_by_role_gate: {
          title: "角色状态门禁已拦截（此刻暂不回复）",
          reason: gateObj?.reason || res?.gate_reason || res?.reason || "根据角色此刻状态，暂时不适合去评论区回复。",
          toastType: "warning",
          toastMsg: "角色状态门禁判定此刻暂不回复",
        },
        no_actionable_items: {
          title: "评论区巡检演练完成 · 暂无待回复的新消息",
          reason: fetched > 0
            ? `已拉取 ${fetched} 条近期消息，均已处理、超出时间范围或不在回复范围内。`
            : "近期没有收到新的 @ 提及或评论回复。",
          toastType: "info",
          toastMsg: "演练完成：暂无需要回复的新消息",
        },
      };
      const meta = statusMeta[runStatus] || null;
      const verdictTitle = meta
        ? meta.title
        : (gateBlocked ? "角色状态门禁已拦截（未真实发评）" : "评论区巡检演练结果（未真实发评）");
      const gateReason = gateObj?.reason
        || res?.gate_reason
        || res?.reason
        || (meta ? meta.reason : "已完成一轮演练巡检（未真实发出任何评论）。");
      const previewItems = Array.isArray(res?.items)
        ? res.items.filter((it) => it && it.decision === "dry_run_reply" && it.reply_text).slice(0, 3)
        : [];

      if (mount) {
        mount.hidden = false;
        mount.innerHTML = `
          <div class="rg-verdict-banner ${isAlertStatus ? "is-block" : "is-silent"}">
            <div class="rg-verdict-title">${escapeHtml(verdictTitle)}</div>
            <div class="rg-verdict-reason">${escapeHtml(gateReason)}</div>
            <div class="rg-chips" style="margin-top:4px">
              <span class="chip">拉取消息：${fetched} 条</span>
              <span class="chip">待评估：${actionable} 条</span>
              <span class="chip">拟回复：${wouldReply} 条</span>
              <span class="chip">已过滤/跳过：${skipped} 条</span>
              ${failed > 0 ? `<span class="chip">失败：${failed} 条</span>` : ""}
            </div>
            ${previewItems.length > 0 ? `
              <div style="margin-top:8px;display:flex;flex-direction:column;gap:6px">
                ${previewItems.map((it) => {
                  const matchedUser = String(it.matched_companion_user || it.bound_user_label || "").trim();
                  const provUsed = String(it.provider_used || "").trim();
                  const pName = String(it.persona_name || "").trim();
                  const metaBadges = [
                    matchedUser ? `<span class="ci-companion-badge">已识别陪伴对象：${escapeHtml(matchedUser)}</span>` : "",
                    pName ? `<span class="chip">人格：${escapeHtml(pName)}</span>` : "",
                    provUsed ? `<span class="ci-model-badge">所用模型：${escapeHtml(resolveProviderDisplayName(provUsed))}</span>` : "",
                  ].filter(Boolean).join("");
                  return `
                    <div class="ci-reply-box">
                      ${metaBadges ? `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:5px">${metaBadges}</div>` : ""}
                      <div><strong>拟回复 @${escapeHtml(it.sender_name || "网友")}：</strong>${escapeHtml(it.reply_text)}</div>
                    </div>
                  `;
                }).join("")}
              </div>
            ` : ""}
          </div>
        `;
      }
      if (meta) {
        showToast(meta.toastMsg, meta.toastType);
      } else {
        showToast(isAlertStatus ? "演练巡检受限（未真实发评）" : "评论区巡检演练完成（未真实发评）", isAlertStatus ? "warning" : "success");
      }
      await loadCommentInteract(true);
    } catch (err) {
      if (mount) {
        mount.hidden = false;
        mount.innerHTML = `<div class="alert-card alert-warning"><div class="alert-card-body"><strong>演练巡检未完成</strong><p class="text-sm" style="margin-top:4px">${escapeHtml(err.message || "请先登录 B 站账号后重试")}</p></div></div>`;
      }
      showToast(err.message || "演练巡检失败", "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "演练巡检一次（不发评论）";
      }
    }
  }

  async function handleRunDouyinCommentInteract() {
    const btn = $("btn-ci-dy-run");
    const mount = $("ci-run-result");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "试查抖音 @ 中…";
    }
    if (mount) {
      mount.hidden = false;
      mount.innerHTML = `<div class="loading-box" style="margin-top:0"><span class="spinner" aria-hidden="true"></span><div><strong>正在试查抖音评论区 @ / 回复消息…</strong><p class="muted-text text-sm">严格受角色状态门禁、主人/白名单范围与风控熔断保护</p></div></div>`;
    }
    try {
      const res = await apiPost("comment-interact/run", { platform: "douyin", respect_role_gate: true, dry_run: false }, 45000);
      const dyRes = (res && res.douyin && typeof res.douyin === "object") ? res.douyin : (res || {});
      const runStatus = String(dyRes.status || "ok").toLowerCase();
      const fetched = Number(dyRes.fetched_count ?? dyRes.fetched ?? 0);
      const actionable = Number(dyRes.actionable_count ?? dyRes.actionable ?? 0);
      const replied = Number(dyRes.replied_count ?? dyRes.replied ?? 0);
      const skipped = Number(dyRes.skipped_count ?? dyRes.skipped ?? 0);
      const failed = Number(dyRes.failed_count ?? dyRes.failed ?? 0);
      const isAlert = ["disabled", "not_logged_in", "daily_cap_reached", "captcha_cooldown", "deferred_by_role_gate", "feed_error", "error", "rate_limited"].includes(runStatus);
      const statusTitles = {
        disabled: "抖音评论区 @ 互动尚未开启",
        not_logged_in: "尚未登录抖音账号",
        daily_cap_reached: "今日抖音评论回复已达上限",
        captcha_cooldown: "抖音评论互动处于风控冷却期（绝不绕过验证）",
        deferred_by_role_gate: "角色状态门禁判定此刻暂不回复",
        no_actionable_items: "抖音评论区试查完成 · 暂无待回复消息",
        feed_error: "拉取抖音评论通知失败",
      };
      const title = statusTitles[runStatus] || "抖音评论区 @ 试查完成";
      const reason = String(dyRes.reason || dyRes.gate?.reason || dyRes.error || (replied > 0 ? `本轮已按规则回复 ${replied} 条抖音评论。` : "已完成一轮抖音评论通知巡检。"));
      if (mount) {
        mount.hidden = false;
        mount.innerHTML = `
          <div class="rg-verdict-banner ${isAlert ? "is-block" : "is-silent"}">
            <div class="rg-verdict-title">${escapeHtml(title)}</div>
            <div class="rg-verdict-reason">${escapeHtml(reason)}</div>
            <div class="rg-chips" style="margin-top:4px">
              <span class="chip">平台：抖音</span>
              <span class="chip">拉取：${fetched} 条</span>
              <span class="chip">待评估：${actionable} 条</span>
              <span class="chip">已回复：${replied} 条</span>
              <span class="chip">跳过：${skipped} 条</span>
              ${failed > 0 ? `<span class="chip">失败：${failed} 条</span>` : ""}
            </div>
          </div>
        `;
      }
      showToast(title, isAlert ? "warning" : "success");
      await loadCommentInteract(true);
    } catch (err) {
      if (mount) {
        mount.hidden = false;
        mount.innerHTML = `<div class="alert-card alert-warning"><div class="alert-card-body"><strong>抖音评论试查未完成</strong><p class="text-sm" style="margin-top:4px">${escapeHtml(err.message || "请检查抖音登录态与风控配置后重试")}</p></div></div>`;
      }
      showToast(err.message || "抖音评论试查失败", "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "手动试查抖音 @";
      }
    }
  }

  async function loadFriends(showFeedback = false) {
    const dyWrap = $("friends-list-douyin");
    if (dyWrap) dyWrap.innerHTML = `<div class="muted-text text-xs">正在读取最近聊过的抖音好友…</div>`;
    try {
      const data = await apiGet("friends", { platform: "all" }, 25000);
      state.friends = {
        douyin: Array.isArray(data?.douyin) ? data.douyin : [],
        bilibili: [],
        companion_targets: Array.isArray(data?.companion_targets) ? data.companion_targets : [],
      };
      if (data?.companion_share_summary && typeof data.companion_share_summary === "object") {
        state.companionShareSummary = data.companion_share_summary;
      }
      state.friendsLoaded = true;
      state.companionTargetsLoaded = true;
      renderFriendPanels();
      renderCompanionTargetsPicker();
      renderCommentInteractBindings();
      if (showFeedback) showToast("好友列表已更新", "success", 2000);
    } catch (err) {
      renderFriendPanels();
      renderCompanionTargetsPicker();
      if (showFeedback) showToast(err.message || "暂时无法读取好友列表，可直接手动输入", "warning");
    }
  }

  async function loadCompanionTargets(showFeedback = false) {
    if (state.companionTargetsLoading) return;
    state.companionTargetsLoading = true;
    const refreshBtn = $("btn-refresh-companion-targets");
    if (refreshBtn) {
      refreshBtn.disabled = true;
      refreshBtn.textContent = "刷新中…";
    }
    try {
      const data = await apiGet("friends", { platform: "companion" }, 15000);
      if (Array.isArray(data?.companion_targets)) {
        state.friends.companion_targets = data.companion_targets;
      }
      if (data?.companion_share_summary && typeof data.companion_share_summary === "object") {
        state.companionShareSummary = data.companion_share_summary;
      }
      state.companionTargetsLoaded = true;
      renderCompanionTargetsPicker();
      renderFriendPanels();
      renderCommentInteractBindings();
      if (showFeedback) showToast("陪伴私聊对象列表已刷新", "success", 1800);
    } catch (err) {
      renderCompanionTargetsPicker();
      if (showFeedback) showToast(err.message || "暂时无法刷新陪伴私聊对象", "warning");
    } finally {
      state.companionTargetsLoading = false;
      if (refreshBtn) {
        refreshBtn.disabled = false;
        refreshBtn.textContent = "刷新对象";
      }
    }
  }

  function formatMonthDayTime(tsSec) {
    const n = Number(tsSec || 0);
    if (!Number.isFinite(n) || n <= 0) return "";
    const d = new Date(n * 1000);
    if (Number.isNaN(d.getTime())) return "";
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    const hh = String(d.getHours()).padStart(2, "0");
    const mi = String(d.getMinutes()).padStart(2, "0");
    return `${mm}-${dd} ${hh}:${mi}`;
  }

  function updateHistoryMetaUi() {
    const pill = $("history-total-pill");
    if (pill) {
      const total = Number(state.historyTotal || 0);
      const allTotal = Number(state.historyAllTotal || total);
      if (state.historyPlatform !== "all" && allTotal > 0 && allTotal !== total) {
        pill.textContent = `${labelPlatform(state.historyPlatform)} ${total} 条 / 共 ${allTotal} 条`;
      } else {
        pill.textContent = `共 ${total} 条`;
      }
    }
    const footer = $("history-footer-bar");
    if (!footer) return;
    const shown = state.history.length;
    const total = Number(state.historyTotal || shown);
    if (state.historySearchActive || total === 0) {
      footer.hidden = true;
      return;
    }
    footer.hidden = false;
    const summaryEl = $("history-footer-summary");
    if (summaryEl) {
      summaryEl.textContent = state.historyHasMore
        ? `当前展示最新 ${shown} 条 / 共 ${total} 条观看记录（顶部搜索框支持检索全部 ${total} 条）`
        : `已展示全部 ${shown} 条观看记录`;
    }
    const moreBtn = $("btn-history-load-more");
    if (moreBtn) moreBtn.hidden = !state.historyHasMore;
    const allBtn = $("btn-history-show-all");
    if (allBtn) allBtn.hidden = !state.historyHasMore;
  }

  function buildHistoryScoreRange(band) {
    if (band === "high") return { min_score: 8.0 };
    if (band === "mid") return { min_score: 6.0, max_score: 7.99 };
    if (band === "low") return { max_score: 5.99 };
    return {};
  }

  function scheduleCoverBackfillRefresh(pendingCount, isSearch = false) {
    if (state.coverBackfillTimer) {
      window.clearTimeout(state.coverBackfillTimer);
      state.coverBackfillTimer = null;
    }
    const pending = Number(pendingCount || 0);
    if (pending <= 0 || state.coverBackfillRetries >= 2 || state.isStandalone) {
      return;
    }
    state.coverBackfillRetries += 1;
    state.coverBackfillTimer = window.setTimeout(() => {
      state.coverBackfillTimer = null;
      if (isSearch && state.historySearchActive && state.historyQuery.trim()) {
        runHistorySearch(true);
      } else if (!isSearch && !state.historySearchActive) {
        loadHistory(true);
      }
    }, 2200);
  }

  let historyRequestSeq = 0;

  async function loadHistory(silent = false) {
    const reqSeq = ++historyRequestSeq;
    const container = $("history-list");
    if (!silent) {
      state.coverBackfillRetries = 0;
      if (state.coverBackfillTimer) {
        window.clearTimeout(state.coverBackfillTimer);
        state.coverBackfillTimer = null;
      }
      if (container) {
        container.innerHTML = `<div class="empty-state">正在读取历史记录…</div>`;
      }
    }
    try {
      const scoreRange = buildHistoryScoreRange(state.historyScoreBand);
      const queryParams = {
        platform: state.historyPlatform,
        sort: state.historySort,
        limit: state.historyLimit,
      };
      if (state.historyState && state.historyState !== "all") queryParams.state = state.historyState;
      if (state.historyAffinity && state.historyAffinity !== "all") queryParams.affinity = state.historyAffinity;
      if (state.historySource && state.historySource !== "all") queryParams.source = state.historySource;
      if (scoreRange.min_score !== undefined) queryParams.min_score = scoreRange.min_score;
      if (scoreRange.max_score !== undefined) queryParams.max_score = scoreRange.max_score;

      const data = await apiGet("history", queryParams);
      if (reqSeq !== historyRequestSeq) return;
      state.history = Array.isArray(data?.items) ? data.items : [];
      state.historyTotal = Number(data?.total ?? state.history.length);
      state.historyAllTotal = Number(data?.all_total ?? state.historyTotal);
      state.historyHasMore = Boolean(data?.has_more ?? (state.historyTotal > state.history.length));
      state.historySearchActive = false;
      state.historySearchMeta = null;
      const metaBar = $("history-search-meta");
      if (metaBar) metaBar.hidden = true;
      const clearBtn = $("btn-history-search-clear");
      if (clearBtn) clearBtn.hidden = !state.historyQuery.trim();
      updateHistoryMetaUi();
      renderHistory();
      scheduleCoverBackfillRefresh(data?.cover_backfill_pending, false);
    } catch (err) {
      if (reqSeq !== historyRequestSeq) return;
      if (container) {
        container.innerHTML = `<div class="empty-state">${escapeHtml(err.message || "暂时无法读取记录")}</div>`;
      }
    }
  }

  async function runHistorySearch(silent = false, customTopK = null) {
    const q = String($("history-search")?.value || state.historyQuery || "").trim();
    state.historyQuery = q;
    if (!q) {
      clearHistorySearch();
      return;
    }
    const reqSeq = ++historyRequestSeq;
    const reqTopK = Math.max(10, Math.min(200, Number(customTopK || 50)));
    const container = $("history-list");
    const metaBar = $("history-search-meta");
    const clearBtn = $("btn-history-search-clear");
    if (clearBtn) clearBtn.hidden = false;
    if (!silent) {
      state.coverBackfillRetries = 0;
      if (state.coverBackfillTimer) {
        window.clearTimeout(state.coverBackfillTimer);
        state.coverBackfillTimer = null;
      }
      if (container) {
        container.innerHTML = `<div class="empty-state">正在检索全库历史看片记忆…</div>`;
      }
    }
    try {
      const data = await apiGet("history/search", {
        q,
        platform: state.historyPlatform,
        top_k: reqTopK,
      });
      if (reqSeq !== historyRequestSeq) return;
      state.history = Array.isArray(data?.items) ? data.items : [];
      state.historySearchActive = true;
      const libTotal = Number(data?.library_total ?? state.historyTotal ?? state.history.length);
      state.historySearchMeta = {
        query: q,
        total: Number(data?.total ?? state.history.length),
        library_total: libTotal,
        top_k: Number(data?.top_k ?? reqTopK),
        fts5_enabled: Boolean(data?.fts5_enabled),
        embedding_enabled: Boolean(data?.embedding_enabled),
      };
      if (metaBar) {
        const modeTxt = state.historySearchMeta.embedding_enabled
          ? "中文全文 + 语义融合检索"
          : (state.historySearchMeta.fts5_enabled ? "本地中文全文检索" : "本地关键词匹配");
        const scopeTxt = libTotal > 0 ? `（覆盖全库共 ${libTotal} 条）` : "";
        const expandHtml = (state.historySearchMeta.total >= reqTopK && reqTopK < 200)
          ? `<button type="button" class="btn btn-ghost btn-xs" data-action="history-search-expand">展开更多匹配（最多 200 条）</button>`
          : "";
        metaBar.hidden = false;
        metaBar.innerHTML = `<span><strong>${escapeHtml(modeTxt)}</strong>${escapeHtml(scopeTxt)} · 关键词「${escapeHtml(q)}」命中 <strong>${state.historySearchMeta.total}</strong> 条视频记忆</span>${expandHtml}`;
        const expandBtn = metaBar.querySelector('[data-action="history-search-expand"]');
        if (expandBtn) {
          expandBtn.addEventListener("click", () => runHistorySearch(false, 200));
        }
      }
      updateHistoryMetaUi();
      renderHistory();
      scheduleCoverBackfillRefresh(data?.cover_backfill_pending, true);
    } catch (err) {
      if (reqSeq !== historyRequestSeq) return;
      showToast(err.message || "检索观看记忆失败", "error");
      if (container) {
        container.innerHTML = `<div class="empty-state">${escapeHtml(err.message || "检索失败")}</div>`;
      }
    }
  }

  function clearHistorySearch() {
    state.historyQuery = "";
    state.historySearchActive = false;
    state.historySearchMeta = null;
    const input = $("history-search");
    if (input) input.value = "";
    const metaBar = $("history-search-meta");
    if (metaBar) metaBar.hidden = true;
    const clearBtn = $("btn-history-search-clear");
    if (clearBtn) clearBtn.hidden = true;
    loadHistory();
  }

  async function handleTogglePin(mediaKey, nextPinned, btnEl) {
    if (!mediaKey) return;
    if (btnEl) btnEl.disabled = true;
    try {
      await apiPost("history/pin", { media_key: mediaKey, pinned: Boolean(nextPinned) });
      showToast(nextPinned ? "已置顶该条视频记忆" : "已取消置顶", "success", 2000);
      if (state.historySearchActive && state.historyQuery.trim()) {
        await runHistorySearch(true);
      } else {
        await loadHistory(true);
      }
      await refreshAll(true);
    } catch (err) {
      showToast(err.message || "切换置顶状态失败", "error");
    } finally {
      if (btnEl) btnEl.disabled = false;
    }
  }

  function renderMemorySummary() {
    const mem = state.status?.memory || {};
    const ftsPill = $("mem-fts-pill");
    if (ftsPill) {
      if (mem.enable_embedding_search) {
        ftsPill.textContent = "全文 + 语义检索已启用";
        ftsPill.className = "mini-badge is-running";
      } else if (mem.fts5_enabled) {
        ftsPill.textContent = "中文全文检索就绪";
        ftsPill.className = "mini-badge is-running";
      } else {
        ftsPill.textContent = "标准检索模式";
        ftsPill.className = "mini-badge";
      }
    }
    const topicCnt = $("mem-topic-count");
    if (topicCnt) topicCnt.textContent = `主题卡 ${Number(mem.topic_count ?? state.topics.length ?? 0)}`;
    const rejCnt = $("mem-rejected-count");
    if (rejCnt) rejCnt.textContent = `被拦截 ${Number(mem.rejected_count ?? state.rejectedVideos.length ?? 0)}`;
    const archCnt = $("mem-archived-count");
    if (archCnt) archCnt.textContent = `已归档 ${Number(mem.archived_count ?? 0)}`;

    const daysInput = $("archive-days-input");
    if (daysInput && !daysInput.dataset.userEdited) {
      daysInput.value = String(getNested(state.config, "memory.archive_after_days", 180));
    }
    const impInput = $("archive-imp-input");
    if (impInput && !impInput.dataset.userEdited) {
      impInput.value = String(getNested(state.config, "memory.archive_max_importance", 0.6));
    }
  }

  function switchMemTab(tabName) {
    if (!["topics", "refresh", "rejected", "archive"].includes(tabName)) return;
    state.activeMemTab = tabName;
    document.querySelectorAll("[data-mem-tab]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.memTab === tabName);
    });
    ["topics", "refresh", "rejected", "archive"].forEach((t) => {
      const pane = $(`mem-pane-${t}`);
      if (pane) pane.hidden = t !== tabName;
    });
    loadActiveMemoryTab(false);
  }

  function loadActiveMemoryTab(silent = false) {
    if (state.activeMemTab === "topics") loadTopics(silent);
    else if (state.activeMemTab === "refresh") loadRefreshCandidates(silent);
    else if (state.activeMemTab === "rejected") loadRejectedAndAudit(silent);
  }

  async function loadTopics(silent = false) {
    const listEl = $("topics-list");
    if (!silent && listEl) listEl.innerHTML = `<div class="empty-state">正在读取跨视频主题卡…</div>`;
    try {
      const data = await apiGet("topics", { limit: 20 });
      state.topics = Array.isArray(data?.items) ? data.items : [];
      const cntEl = $("mem-topic-count");
      if (cntEl) cntEl.textContent = `主题卡 ${state.topics.length}`;
      renderTopics();
    } catch (err) {
      if (listEl) listEl.innerHTML = `<div class="empty-state">${escapeHtml(err.message || "暂时无法读取主题汇总")}</div>`;
    }
  }

  function renderTopics() {
    const listEl = $("topics-list");
    if (!listEl) return;
    const items = Array.isArray(state.topics) ? state.topics : [];
    if (items.length === 0) {
      listEl.innerHTML = `<div class="empty-state">还没有跨视频主题卡——多看几条同主题视频后，点上方「立即归纳主题」即可生成</div>`;
      return;
    }
    listEl.innerHTML = items.map((t) => {
      const bullets = Array.isArray(t.bullets) ? t.bullets.filter(Boolean) : [];
      return `
        <article class="topic-card">
          <div class="topic-card-head">
            <span class="topic-card-title">${escapeHtml(t.topic || "主题汇总")}</span>
            <span class="chip tabular">归纳自 ${Number(t.source_count || (t.media_keys?.length || 0))} 条视频</span>
          </div>
          <p class="text-sm">${escapeHtml(t.summary || "暂无主题总结")}</p>
          ${bullets.length > 0 ? `<ul class="topic-bullets">${bullets.map((b) => `<li>${escapeHtml(b)}</li>`).join("")}</ul>` : ""}
          <div class="muted-text text-xs">更新于 ${escapeHtml(formatRelativeTime(t.updated_at))}</div>
        </article>
      `;
    }).join("");
  }

  async function handleSynthesizeTopics() {
    const btn = $("btn-synthesize-topics");
    const topic = String($("topic-synth-input")?.value || "").trim();
    if (btn) {
      btn.disabled = true;
      btn.textContent = "正在归纳…";
    }
    try {
      const res = await apiPost("topics/synthesize", { topic, force: true }, 60000);
      const count = Array.isArray(res?.synthesized) ? res.synthesized.length : 0;
      if (count > 0) {
        showToast(`已完成 ${count} 个跨视频主题归纳`, "success");
      } else if (res?.status === "insufficient_videos") {
        showToast("该主题下可归纳的视频不足 2 条", "warning");
      } else {
        showToast("已完成主题扫描（暂无新增需归纳主题）", "info");
      }
      await loadTopics(true);
      await refreshAll(true);
    } catch (err) {
      showToast(err.message || "主题归纳未完成", "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "立即归纳主题";
      }
    }
  }

  async function loadRefreshCandidates(silent = false) {
    const listEl = $("refresh-candidates-list");
    if (!silent && listEl) listEl.innerHTML = `<div class="empty-state">正在扫描待刷新低质记录…</div>`;
    try {
      const data = await apiGet("history/refresh-candidates", { platform: "all", limit: 20 });
      state.refreshCandidates = Array.isArray(data?.items) ? data.items : [];
      renderRefreshCandidates();
    } catch (err) {
      if (listEl) listEl.innerHTML = `<div class="empty-state">${escapeHtml(err.message || "暂时无法读取待刷新列表")}</div>`;
    }
  }

  function renderRefreshCandidates() {
    const listEl = $("refresh-candidates-list");
    if (!listEl) return;
    const items = Array.isArray(state.refreshCandidates) ? state.refreshCandidates : [];
    if (items.length === 0) {
      listEl.innerHTML = `<div class="empty-state">很棒！当前没有需要刷新重算的低质历史记忆</div>`;
      return;
    }
    listEl.innerHTML = items.map((c) => {
      const plat = c.platform === "douyin" ? "douyin" : "bilibili";
      const tagCls = plat === "douyin" ? "tag-douyin" : "tag-bilibili";
      return `
        <div class="mem-row">
          <div class="mem-row-main">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span class="platform-tag ${tagCls}">${escapeHtml(labelPlatform(plat))}</span>
              <span class="status-pill pill-warning">${escapeHtml(labelConfidence(c.confidence) || "低可信度")}</span>
              <span class="version-badge">v${Number(c.digest_version || 1)}</span>
            </div>
            <div class="mem-row-title">${escapeHtml(c.title || c.media_key || "未命名视频")}</div>
            <div class="muted-text text-xs">${c.author_name ? `作者：${escapeHtml(c.author_name)} · ` : ""}收录于 ${escapeHtml(formatRelativeTime(c.created_at))}</div>
          </div>
          <div class="mem-row-actions">
            <button type="button" class="btn btn-primary btn-xs" data-refresh-key="${escapeHtml(c.media_key)}">重算记忆</button>
          </div>
        </div>
      `;
    }).join("");
  }

  async function handleRefreshDigest(mediaKey, btnEl) {
    if (!mediaKey) return;
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.textContent = "重算中…";
    }
    try {
      const res = await apiPost("history/refresh", { media_key: mediaKey, reason: "manual", force: true }, 90000);
      showToast(res?.skipped ? "该记录仍在刷新冷却期内" : "已重算并升级该条视频记忆", "success");
      await loadRefreshCandidates(true);
      await loadHistory(true);
      await refreshAll(true);
    } catch (err) {
      showToast(err.message || "刷新重算失败（已完整保留旧记忆）", "warning");
    } finally {
      if (btnEl) {
        btnEl.disabled = false;
        btnEl.textContent = "重算记忆";
      }
    }
  }

  async function loadRejectedAndAudit(silent = false) {
    const rejEl = $("rejected-videos-list");
    const audEl = $("gate-audit-list");
    if (!silent && rejEl) rejEl.innerHTML = `<div class="empty-state">正在读取被拦截记录…</div>`;
    if (!silent && audEl) audEl.innerHTML = `<div class="empty-state">正在读取门禁审计流水…</div>`;
    try {
      const data = await apiGet("history/rejected", { limit: 30 });
      state.rejectedVideos = Array.isArray(data?.rejected_videos) ? data.rejected_videos : [];
      state.gateAudit = Array.isArray(data?.gate_audit) ? data.gate_audit : [];
      state.contentHashCollisions = Array.isArray(data?.content_hash_collisions) ? data.content_hash_collisions : [];
      renderRejectedAndAudit();
    } catch (err) {
      if (rejEl) rejEl.innerHTML = `<div class="empty-state">${escapeHtml(err.message || "暂时无法读取拦截记录")}</div>`;
      if (audEl) audEl.innerHTML = `<div class="empty-state">${escapeHtml(err.message || "暂时无法读取审计流水")}</div>`;
    }
  }

  function renderRejectedAndAudit() {
    const rejEl = $("rejected-videos-list");
    const audEl = $("gate-audit-list");
    const diagEl = $("collision-diag-summary");
    if (diagEl) {
      diagEl.textContent = `重复冲突检查：${state.contentHashCollisions.length} 组`;
    }
    const cntEl = $("mem-rejected-count");
    if (cntEl) cntEl.textContent = `被拦截 ${state.rejectedVideos.length}`;

    if (rejEl) {
      if (state.rejectedVideos.length === 0) {
        rejEl.innerHTML = `<div class="empty-state">当前没有留存的被拦截视频（可在「详细设置 → 06 记忆治理」开启保留以便人工恢复）</div>`;
      } else {
        rejEl.innerHTML = state.rejectedVideos.map((v) => {
          const plat = v.platform === "douyin" ? "douyin" : "bilibili";
          const tagCls = plat === "douyin" ? "tag-douyin" : "tag-bilibili";
          return `
            <div class="mem-row">
              <div class="mem-row-main">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                  <span class="platform-tag ${tagCls}">${escapeHtml(labelPlatform(plat))}</span>
                  <span class="status-pill pill-warning">${escapeHtml(v.reject_reason || "门禁拦截")}</span>
                </div>
                <div class="mem-row-title">${escapeHtml(v.title || v.media_key || "被拦截视频")}</div>
                ${v.summary ? `<div class="muted-text text-xs">${escapeHtml(v.summary)}</div>` : ""}
              </div>
              <div class="mem-row-actions">
                <button type="button" class="btn btn-secondary btn-xs" data-restore-key="${escapeHtml(v.media_key)}">恢复入库</button>
              </div>
            </div>
          `;
        }).join("");
      }
    }

    if (audEl) {
      if (state.gateAudit.length === 0) {
        audEl.innerHTML = `<div class="empty-state">暂无近期门禁审计流水</div>`;
      } else {
        audEl.innerHTML = state.gateAudit.slice(0, 15).map((a) => {
          const gateLabel = a.gate === "companion_promote" ? "陪伴写回门禁" : "入库质量门禁";
          const decCls = a.decision === "restored"
            ? "pill-success"
            : (a.decision === "soft_promoted" ? "pill-info" : "pill-warning");
          const decTxt = a.decision === "restored"
            ? "已恢复"
            : (a.decision === "soft_promoted" ? "降权软写入" : "已拦截");
          return `
            <div class="mem-row">
              <div class="mem-row-main">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                  <span class="chip">${escapeHtml(gateLabel)}</span>
                  <span class="status-pill ${decCls}">${escapeHtml(decTxt)}</span>
                  <span class="muted-text text-xs">${escapeHtml(formatRelativeTime(a.created_at))}</span>
                </div>
                <div class="muted-text text-xs">原因：${escapeHtml(a.reason || "规则触发")}</div>
              </div>
            </div>
          `;
        }).join("");
      }
    }
  }

  async function handleRestoreRejected(mediaKey, btnEl) {
    if (!mediaKey) return;
    if (btnEl) btnEl.disabled = true;
    try {
      await apiPost("history/restore", { media_key: mediaKey });
      showToast("已恢复该条视频记忆并加入检索索引", "success");
      await loadRejectedAndAudit(true);
      await loadHistory(true);
      await refreshAll(true);
    } catch (err) {
      showToast(err.message || "恢复被拦截视频失败", "error");
    } finally {
      if (btnEl) btnEl.disabled = false;
    }
  }

  async function handleArchiveVideos(dryRun) {
    const maxAgeDays = Math.max(1, parseInt($("archive-days-input")?.value || "180", 10) || 180);
    const maxImportance = Math.max(0, parseFloat($("archive-imp-input")?.value || "0.6") || 0.6);
    if (!dryRun) {
      const ok = await askConfirm(
        "确认归档冷视频记忆",
        `将超过 ${maxAgeDays} 天未访问、未置顶且重要度低于 ${maxImportance} 的旧看片记录移入归档表（已置顶和高评分视频不受影响）。确定执行吗？`,
        "确认归档"
      );
      if (!ok) return;
    }
    const box = $("archive-result-box");
    try {
      const res = await apiPost("history/archive", {
        dry_run: Boolean(dryRun),
        max_age_days: maxAgeDays,
        max_importance: maxImportance,
      });
      const candCnt = Number(res?.candidate_count || 0);
      const archCnt = Number(res?.archived_count || 0);
      if (box) {
        box.hidden = false;
        box.textContent = dryRun
          ? `归档预览（未移动数据）：按「>${maxAgeDays} 天且重要度 < ${maxImportance}」筛选，当前共有 ${candCnt} 条冷记录符合归档条件。`
          : `归档完成：已将 ${archCnt} 条陈旧低重要度记录移入归档表，主表更轻快了。`;
      }
      showToast(dryRun ? `预览完成：${candCnt} 条可归档` : `已归档 ${archCnt} 条冷记录`, "success");
      if (!dryRun) {
        await loadHistory(true);
        await refreshAll(true);
      }
    } catch (err) {
      showToast(err.message || "执行冷数据归档失败", "error");
    }
  }

  /* ========================================================================
     8. Render: Overview Tab
     ======================================================================== */

  function resolveProviderDisplayName(id) {
    const pid = String(id || "").trim();
    if (!pid) return "跟随当前聊天默认大脑";
    const pools = [
      state.providers.chat_providers,
      state.providers.stt_providers,
      state.providers.embedding_providers,
    ];
    for (const pool of pools) {
      if (!Array.isArray(pool)) continue;
      const found = pool.find((p) => p && p.id === pid);
      if (found) {
        return formatProviderLabel(found) || pid;
      }
    }
    return pid;
  }

  function renderOverview() {
    const st = state.status;
    if (!st) return;

    $("plugin-version").textContent = `v${st.plugin_version || "1.5.5"}`;

    // 1. Readiness Banner, Connection Pill & 4-KPI Strip
    const cl = st.checklist || {};
    const rg = st.role_gate || {};
    const checkItems = [
      { key: "account_ready", label: "账号已连接", done: Boolean(cl.account_ready) },
      { key: "model_ready", label: "视频大脑就绪", done: Boolean(cl.model_ready) },
      { key: "share_ready", label: "QQ 分享方案就绪", done: Boolean(cl.share_ready) },
      { key: "companion_ready", label: "陪伴/好友就绪", done: Boolean(cl.friend_ready || st.companion?.detected) },
    ];
    const missingCount = checkItems.filter((i) => !i.done).length;
    const coreMissing = [!cl.account_ready, !cl.model_ready].filter(Boolean).length;

    const connPill = $("connection-pill");
    if (connPill) {
      if (state.isStandalone) {
        connPill.dataset.state = "warn";
        connPill.textContent = "演示预览";
      } else if (missingCount === 0) {
        connPill.dataset.state = "ok";
        connPill.textContent = "服务在线";
      } else {
        connPill.dataset.state = "warn";
        connPill.textContent = "待完善配置";
      }
    }

    const kpiCard = $("kpi-readiness-card");
    const kpiVal = $("kpi-readiness-val");
    const kpiSub = $("kpi-readiness-sub");
    if (kpiCard) kpiCard.dataset.tone = missingCount === 0 ? "ok" : "warn";
    if (kpiVal) kpiVal.textContent = missingCount === 0 ? "已就绪" : `还差 ${missingCount} 步`;
    if (kpiSub) kpiSub.textContent = missingCount === 0 ? "双平台看片与门禁正常" : "点击下方快速向导补全";

    const banner = $("readiness-banner");
    const title = $("readiness-title");
    const desc = $("readiness-desc");
    const cta = $("btn-banner-cta");
    const wizDot = $("wizard-dot");

    banner.classList.remove("is-loading", "is-ready", "is-pending");
    if (missingCount === 0) {
      banner.classList.add("is-ready");
      title.textContent = "已就绪 · 全链路正常运行";
      desc.textContent = "账号连接、视频大脑、角色状态门禁与 QQ 智能分享均已就位，随时可以发链接看片或自然分享。";
      cta.textContent = "去试看台测一条";
      cta.dataset.action = "sandbox";
      wizDot.hidden = true;
    } else {
      banner.classList.add("is-pending");
      title.textContent = `还差 ${missingCount} 步即可完整开箱使用`;
      desc.textContent = coreMissing > 0
        ? "跟着三步快速向导扫码连上账号并挑好视频大脑，两分钟就能开始一起刷视频。"
        : "基础看片已可用，继续确认分享策略或陪伴联动即可解锁完整体验。";
      cta.textContent = "去快速向导 →";
      cta.dataset.action = "wizard";
      wizDot.hidden = false;
    }

    $("readiness-pills").innerHTML = checkItems
      .map((item) => `<span class="check-pill ${item.done ? "is-done" : "is-todo"}">${item.done ? "✓" : "○"} ${escapeHtml(item.label)}</span>`)
      .join("");

    syncWatchlistBadges(st.watchlist_pending_count ?? state.watchlistPendingCount);

    const kpiRgVal = $("kpi-rolegate-val");
    const kpiRgSub = $("kpi-rolegate-sub");
    if (kpiRgVal) kpiRgVal.textContent = labelGateMode(rg.gate_mode);
    if (kpiRgSub) {
      if (rg.next_recheck_minutes) {
        kpiRgSub.textContent = `约 ${Number(rg.next_recheck_minutes)} 分钟后动态复检`;
      } else {
        kpiRgSub.textContent = st.companion?.detected ? "联动陪伴实时作息" : "独立模式运行";
      }
    }

    // 2. Breakers Banner
    renderBreakers();

    // 3. Douyin Card
    const dy = st.accounts?.douyin || {};
    const dyPlat = st.platforms?.douyin || {};
    const dyView = formatDouyinAccountView(dy);
    const dyPill = $("dy-account-pill");
    dyPill.className = dyView.pillCls;
    dyPill.textContent = dyView.pillText;
    const dyCdpBadge = $("dy-cdp-badge");
    if (dyCdpBadge) {
      dyCdpBadge.hidden = !(Boolean(dy.cdp_mode) && Boolean(dy.cdp_connected));
    }
    renderAvatar($("dy-avatar"), dy.avatar, dyView.avatarFallback);
    $("dy-nickname").textContent = dyView.overviewName;
    $("dy-status-text").textContent = dyView.overviewStatus;
    $("btn-dy-login").textContent = dyView.loggedIn
      ? "重新登录"
      : (dy.effective_headless ? "凭证导入" : "扫码登录");
    const dyLogoutBtn = $("btn-dy-logout");
    dyLogoutBtn.hidden = !dyView.loggedIn;
    dyLogoutBtn.disabled = Boolean(state.logoutInFlight.douyin);
    dyLogoutBtn.textContent = state.logoutInFlight.douyin ? "退出中…" : "退出登录";

    const dyCooldownStrip = $("dy-cooldown-strip");
    if (dyCooldownStrip) {
      const inCooldown = Boolean(dy.captcha_tripped);
      dyCooldownStrip.hidden = !inCooldown;
      if (inCooldown) {
        const titleEl = $("dy-cooldown-title");
        const scopeEl = $("dy-cooldown-scope");
        const remSec = Number(dy.captcha_remaining_s || 0);
        if (titleEl) {
          titleEl.textContent = remSec > 0
            ? `抖音浏览器安全冷却中 · 约 ${formatCountdown(remSec)} 后自动恢复`
            : "抖音浏览器安全冷却保护中";
        }
        if (scopeEl) {
          scopeEl.textContent = "仅暂停抖音自动刷片与抖音私信；粘贴抖音链接看片、抖音热榜与 B 站全链路均 100% 正常可用。";
        }
      }
    }

    const dyDmBadge = $("dy-dm-badge");
    const dyToggle = $("toggle-overview-dy-dm");
    dyToggle.checked = Boolean(dyPlat.enabled);
    if (dyPlat.running && dyPlat.client_healthy === false) {
      dyDmBadge.className = "mini-badge is-warn";
      dyDmBadge.textContent = dyPlat.poll_state === "waiting_login" ? "等待登录" : "暂不可用";
    } else if (dyPlat.running) {
      dyDmBadge.className = "mini-badge is-running";
      dyDmBadge.textContent = "运行中";
    } else if (dyPlat.enabled) {
      dyDmBadge.className = "mini-badge is-warn";
      dyDmBadge.textContent = "已开启 · 等待登录";
    } else {
      dyDmBadge.className = "mini-badge";
      dyDmBadge.textContent = "未开启";
    }

    // 4. Bilibili Card (QQ-first; no Bilibili DM toggle)
    const bili = st.accounts?.bilibili || {};
    const biliPill = $("bili-account-pill");
    if (bili.logged_in && bili.need_refresh) {
      biliPill.className = "status-pill pill-warning";
      biliPill.textContent = "建议重扫";
    } else if (bili.logged_in) {
      biliPill.className = "status-pill pill-success";
      biliPill.textContent = "已连接";
    } else {
      biliPill.className = "status-pill pill-neutral";
      biliPill.textContent = "未登录";
    }
    renderAvatar($("bili-avatar"), bili.avatar, bili.nickname || "B");
    $("bili-nickname").textContent = bili.logged_in ? (bili.nickname || "B站已登录账号") : "尚未登录 B 站账号";
    const biliLvl = $("bili-level");
    if (bili.logged_in && Number(bili.level) > 0) {
      biliLvl.textContent = `LV${Number(bili.level)}`;
      biliLvl.hidden = false;
    } else {
      biliLvl.hidden = true;
    }
    $("bili-status-text").textContent = bili.status_text || (bili.logged_in
      ? "已登录 · 用于高清视频 / AI 字幕 / 热门刷片与防风控（分享均在 QQ 进行）"
      : "扫码可解锁高清视频、AI 字幕与热门刷片防风控，收看与分享全部在 QQ 内完成");
    $("btn-bili-login").textContent = bili.logged_in ? "切换扫码" : "扫码登录";
    $("btn-bili-logout").hidden = !bili.logged_in;
    const roomOwner = bili.logged_in ? String(bili.uid || bili.nickname || "active") : "";
    if (roomOwner !== currentRoomOwner) {
      currentRoomOwner = roomOwner;
      closeRoomAccess();
    }

    const biliArBadge = $("bili-auto-refresh-badge");
    const biliArMeta = $("bili-auto-refresh-meta");
    if (biliArBadge && biliArMeta) {
      const lastRefText = formatMonthDayTime(bili.last_refreshed_at);
      if (!bili.logged_in) {
        biliArBadge.className = "mini-badge";
        biliArBadge.textContent = bili.auto_refresh_label || "扫码登录后自动开启";
        biliArMeta.textContent = "支持免重扫 RSA-OAEP 静默续期";
      } else if (bili.auto_refresh_ready) {
        biliArBadge.className = bili.need_refresh ? "mini-badge is-warn" : "mini-badge is-running";
        biliArBadge.textContent = bili.auto_refresh_label || "自动续期正常";
        biliArMeta.textContent = lastRefText ? `上次续期 ${lastRefText}` : "免重扫静默续期就绪";
      } else {
        biliArBadge.className = "mini-badge is-warn";
        biliArBadge.textContent = bili.auto_refresh_label || "旧登录缺续期凭证 · 建议重扫";
        biliArMeta.textContent = "重扫一次即可开启免重扫自动续期";
      }
    }

    const summary = st.config_summary || {};
    const biliQqMode = summary.bilibili_qq_share_mode || "smart_video_miniapp_link";
    const biliQqBadge = $("bili-qq-mode-badge");
    biliQqBadge.textContent = labelBiliQqMode(biliQqMode);
    biliQqBadge.className = biliQqMode === "off" ? "mini-badge" : "mini-badge is-running";

    // 5. Companion Card
    const comp = st.companion || {};
    const compPill = $("companion-pill");
    if (comp.detected) {
      compPill.className = "status-pill pill-success";
      compPill.textContent = "已联动";
    } else {
      compPill.className = "status-pill pill-neutral";
      compPill.textContent = "独立模式";
    }
    $("companion-version").textContent = comp.detected
      ? `陪伴插件 ${comp.version ? `v${comp.version}` : "已就绪"}`
      : "未检测到陪伴插件";
    $("companion-paired").textContent = comp.detected
      ? `${Number(comp.paired_count || 0)} 位好友`
      : "使用基础会话推送";
    $("companion-path").textContent = comp.path_1a_ready ? "主动分享通路已就绪" : "按配置常规投递";

    // 6. Model Card
    const mdl = st.model || {};
    const mdlPill = $("model-pill");
    if (cl.model_ready !== false) {
      mdlPill.className = "status-pill pill-success";
      mdlPill.textContent = "已就绪";
    } else {
      mdlPill.className = "status-pill pill-warning";
      mdlPill.textContent = "待选择";
    }
    $("model-vision-name").textContent = resolveProviderDisplayName(mdl.vision_provider_id);
    $("model-active-name").textContent = resolveProviderDisplayName(mdl.active_provider_id);
    const sttInfoEl = $("model-stt-info");
    if (sttInfoEl) {
      const sttAvail = Boolean(mdl.stt_available || st.stt_available);
      if (mdl.use_stt_fallback === false) {
        sttInfoEl.textContent = "已关闭";
      } else if (sttAvail) {
        const effSttId = String(mdl.stt_provider_id || st.stt_provider_id || "").trim();
        const sttHit = (effSttId && (state.providers.stt_providers || []).find((p) => p.id === effSttId)) || null;
        const sttLabel = (sttHit ? formatProviderLabel(sttHit) : "")
          || mdl.stt_provider_label
          || effSttId
          || "默认 STT";
        sttInfoEl.textContent = `已就绪 · ${sttLabel}`;
      } else {
        sttInfoEl.textContent = "未配置 STT（靠字幕/画面）";
      }
    }
    populateSttProviderSelect();
    populateEmbeddingProviderSelect();
    $("model-stream-info").textContent = `非流式请求 · ${mdl.understanding_timeout_s || 60}s 总超时`;

    // 7. Usage & Share Summary Card (+ KPI Usage Card)
    const usage = st.usage || {};
    const watches = Number(usage.watches || 0);
    const rawWatchLimit = Number(usage.daily_watch_limit ?? 20);
    const watchLimit = Number.isFinite(rawWatchLimit)
      ? (rawWatchLimit < 0 ? -1 : Math.max(1, rawWatchLimit))
      : 20;
    const shares = Number(usage.shares || 0);
    const rawShareLimit = Number(usage.daily_share_limit ?? 5);
    const shareLimit = Number.isFinite(rawShareLimit) ? rawShareLimit : 5;

    const kpiUsageVal = $("kpi-usage-val");
    const kpiUsageSub = $("kpi-usage-sub");
    if (kpiUsageVal) {
      kpiUsageVal.textContent = shareLimit === 0
        ? `${watches} / ${formatCapDisplay(watchLimit)} · 仅静默`
        : `${watches} / ${formatCapDisplay(watchLimit)} · ${shares} / ${formatCapDisplay(shareLimit)}`;
    }
    if (kpiUsageSub) kpiUsageSub.textContent = usage.date ? `${usage.date} 统计` : "今日统计";

    $("usage-date").textContent = usage.date ? `${usage.date} 统计` : "今日统计";
    $("usage-watches-text").textContent = `${watches} / ${formatCapDisplay(watchLimit)}`;
    $("usage-watches-bar").style.width = watchLimit < 0
      ? (watches > 0 ? "18%" : "0%")
      : `${Math.min(100, Math.round((watches / watchLimit) * 100))}%`;

    $("usage-shares-text").textContent = shareLimit === 0
      ? `${shares}（已关主动）`
      : `${shares} / ${formatCapDisplay(shareLimit)}`;
    $("usage-shares-bar").style.width = shareLimit > 0
      ? `${Math.min(100, Math.round((shares / shareLimit) * 100))}%`
      : (shareLimit < 0 && shares > 0 ? "18%" : "0%");

    const chips = [
      `B站→QQ：${labelBiliQqMode(biliQqMode)}`,
      `QQ通用：${labelShareMode(summary.qq_share_mode)}`,
      `抖音私信：${labelShareMode(summary.douyin_share_mode)}`,
      summary.auto_browse_enabled ? "定时刷片：开启" : "定时刷片：关闭",
    ];
    $("share-mode-summary").innerHTML = chips.map((c) => `<span class="chip">${escapeHtml(c)}</span>`).join("");

    // 8. Role-State Browse Gate Card
    renderRoleGateCard(rg);

    // 9. Bilibili Risk Governance & Emergency Read-Only Card
    renderBiliRiskCard(st.bili_risk || {});
  }

  function labelBiliRiskTrigger(raw) {
    const k = String(raw || "").trim().toLowerCase();
    if (!k) return "";
    if (k === "manual" || k === "dashboard" || k === "web_api" || k === "operator") return "手动切换";
    if (
      k === "auto"
      || k === "auto_risk"
      || k === "risk"
      || k.includes("shadow")
      || k.includes("12015")
      || k.includes("captcha")
      || k.includes("state_17")
    ) {
      return "风控自动保护";
    }
    if (k === "command" || k === "chat") return "指令切换";
    return String(raw).trim();
  }

  function renderBiliRiskCard(risk) {
    const info = risk && typeof risk === "object" ? risk : {};
    const card = $("card-bili-risk-hub");
    const isEmergency = Boolean(info.emergency_read_only);
    if (card) card.classList.toggle("is-emergency", isEmergency);

    const modePill = $("bili-risk-mode-pill");
    if (modePill) {
      modePill.className = `status-pill ${isEmergency ? "pill-danger" : "pill-success"}`;
      modePill.textContent = isEmergency ? "紧急只读中" : "正常读写";
    }

    const quietPill = $("bili-risk-quiet-pill");
    if (quietPill) {
      const qRange = String(info.local_quiet_hours || "").trim();
      if (info.in_local_quiet_hours) {
        quietPill.className = "mini-badge is-warn";
        quietPill.textContent = `本地作息静默中（${qRange || "已生效"}）`;
        quietPill.hidden = false;
      } else if (qRange) {
        quietPill.className = "mini-badge";
        quietPill.textContent = `本地静默 ${qRange}`;
        quietPill.hidden = false;
      } else {
        quietPill.hidden = true;
      }
    }

    const subEl = $("bili-risk-subtitle");
    if (subEl) {
      subEl.textContent = isEmergency
        ? "紧急只读中（已冻结评论 / 私信 / 主动 @ 写操作，看片与读取不受影响）"
        : "账号级共享冷却、全局写预算、自适应轮询地板与吞评自动保护均在实时守护";
    }

    const toggleBtn = $("btn-bili-emergency-ro");
    if (toggleBtn) {
      toggleBtn.disabled = Boolean(state.biliRiskBusy);
      toggleBtn.className = `btn btn-sm ${isEmergency ? "btn-primary" : "btn-warning"}`;
      toggleBtn.textContent = state.biliRiskBusy
        ? "切换中…"
        : (isEmergency ? "恢复读写" : "切入紧急只读");
    }

    const alertBanner = $("bili-risk-alert-banner");
    const alertTitle = $("bili-risk-alert-title");
    const alertText = $("bili-risk-alert-text");
    const lastAlert = info.last_alert && typeof info.last_alert === "object" ? info.last_alert : {};
    if (alertBanner && alertTitle && alertText) {
      if (isEmergency) {
        alertBanner.className = "bili-risk-alert-banner is-danger";
        alertTitle.textContent = "已开启 B 站紧急只读模式";
        const reasonStr = String(info.emergency_reason || "已冻结全部 B 站写动作").trim();
        const trigLabel = labelBiliRiskTrigger(info.emergency_triggered_by);
        const trigStr = trigLabel ? `来源：${trigLabel}` : "";
        const timeStr = Number(info.emergency_updated_at || 0) > 0
          ? `（${formatRelativeTime(info.emergency_updated_at)}）`
          : "";
        alertText.textContent = [reasonStr, trigStr].filter(Boolean).join(" · ") + timeStr;
        alertBanner.hidden = false;
      } else if (String(lastAlert.message || "").trim()) {
        alertBanner.className = "bili-risk-alert-banner";
        alertTitle.textContent = "最近风控提醒";
        const atStr = Number(lastAlert.at || 0) > 0 ? `（${formatRelativeTime(lastAlert.at)}）` : "";
        alertText.textContent = `${String(lastAlert.message).trim()}${atStr}`;
        alertBanner.hidden = false;
      } else {
        alertBanner.hidden = true;
      }
    }

    // 1. Global write budget
    const wb = info.write_budget && typeof info.write_budget === "object" ? info.write_budget : {};
    const minUsed = Number(wb.minute_used || 0);
    const minLim = Number(wb.minute_limit ?? 8);
    const dayUsed = Number(wb.day_used || 0);
    const dayLim = Number(wb.day_limit ?? 60);
    const dayLimText = dayLim < 0 ? "无上限" : String(dayLim);
    const budgetValEl = $("bili-risk-budget-val");
    const budgetSubEl = $("bili-risk-budget-sub");
    if (budgetValEl) {
      budgetValEl.textContent = `分钟 ${minUsed}/${minLim} · 今日 ${dayUsed}/${dayLimText}`;
    }
    if (budgetSubEl) {
      budgetSubEl.textContent = dayLim < 0
        ? "日写上限已设为无上限，仍保留分钟级防突发保护"
        : "覆盖评论回复、主动 @ 与站内写动作原子配额";
    }

    // 2. Account & multi-layer active cooldowns
    const activeCooldowns = Array.isArray(info.active_cooldowns) ? info.active_cooldowns : [];
    const accRem = Number(info.account_cooldown_remaining_s || 0);
    const cdValEl = $("bili-risk-cooldown-val");
    const cdSubEl = $("bili-risk-cooldown-sub");
    if (cdValEl && cdSubEl) {
      if (activeCooldowns.length > 0 || accRem > 0) {
        const maxRem = Math.max(accRem, ...activeCooldowns.map((c) => Number(c.remaining_s || 0)));
        const cnt = Math.max(activeCooldowns.length, accRem > 0 ? 1 : 0);
        cdValEl.textContent = `${cnt} 层冷却中 · 约 ${formatCountdown(maxRem)}`;
        const streak = Number(info.account_backoff_streak || 0);
        cdSubEl.textContent = info.account_cooldown_reason
          ? `${info.account_cooldown_reason}${streak > 0 ? `（退避阶梯 ${streak}）` : ""}`
          : "点击右上角「清空全部冷却」可同步重置各层冷却";
      } else {
        cdValEl.textContent = "全线畅通";
        cdSubEl.textContent = "账号总线 / 接口层 / 评论与私信均无活跃冷却";
      }
    }

    const chipsWrap = $("bili-risk-cooldown-chips");
    if (chipsWrap) {
      if (activeCooldowns.length === 0) {
        chipsWrap.hidden = true;
        chipsWrap.innerHTML = "";
      } else {
        chipsWrap.hidden = false;
        chipsWrap.innerHTML = activeCooldowns.slice(0, 8).map((c) => {
          const label = String(c.label || c.key || c.layer || "冷却项");
          const rem = formatCountdown(c.remaining_s || 0);
          const reason = String(c.reason || "").trim();
          return `<span class="bili-risk-cd-chip" title="${escapeHtml(reason || label)}">${escapeHtml(label)} · ${escapeHtml(rem)}</span>`;
        }).join("");
      }
    }

    // 3. Adaptive polling floor ladder
    const floors = info.polling_floors && typeof info.polling_floors === "object" ? info.polling_floors : {};
    const cFloor = floors.comment_poll || {};
    const dFloor = floors.dm_poll || {};
    const cStep = Number(cFloor.step || 0);
    const dStep = Number(dFloor.step || 0);
    const floorValEl = $("bili-risk-floor-val");
    const floorSubEl = $("bili-risk-floor-sub");
    if (floorValEl && floorSubEl) {
      if (cStep <= 0 && dStep <= 0) {
        floorValEl.textContent = "基准正常";
        floorSubEl.textContent = "评论与私信均按基准周期轮询（未触发降频升档）";
      } else {
        const parts = [];
        if (cStep > 0) parts.push(`评论 ${Math.round(Number(cFloor.floor_s || 60))}s (档 ${cStep})`);
        if (dStep > 0) parts.push(`私信 ${Math.round(Number(dFloor.floor_s || 60))}s (档 ${dStep})`);
        floorValEl.textContent = parts.join(" · ");
        floorSubEl.textContent = "连续 6 小时平稳无新风控将自动逐档回落";
      }
    }

    // 4. Shadow-hidden streak & alert status
    const shadowStreak = Number(info.shadow_hidden_streak || 0);
    const shadowThresh = Math.max(1, Number(info.shadow_hidden_threshold ?? 2));
    const autoPause = info.auto_pause_on_risk !== false;
    const shadowValEl = $("bili-risk-shadow-val");
    const shadowSubEl = $("bili-risk-shadow-sub");
    if (shadowValEl && shadowSubEl) {
      shadowValEl.textContent = `${shadowStreak} / ${shadowThresh} 次`;
      shadowSubEl.textContent = autoPause
        ? (shadowStreak > 0 ? "连续仅自己可见计数，达阈值自动切入紧急只读" : "已开启达阈值自动切入只读并去重告警")
        : "自动切入只读已关闭（仅计数提示）";
    }

    // 5. Collapsible recent 5-minute top endpoints attribution
    const eps = Array.isArray(info.recent_top_endpoints) ? info.recent_top_endpoints : [];
    const epSummary = $("bili-risk-endpoints-summary");
    const epList = $("bili-risk-endpoints-list");
    if (epSummary) {
      const totalReqs = eps.reduce((acc, e) => acc + Number(e.count || 0), 0);
      epSummary.textContent = eps.length > 0
        ? `最近 5 分钟 B 站请求归因（Top ${Math.min(8, eps.length)} · 共 ${totalReqs} 次）`
        : "最近 5 分钟 B 站请求归因（Top 8）";
    }
    if (epList) {
      if (eps.length === 0) {
        epList.innerHTML = `<div class="muted-text text-xs">暂无近 5 分钟 B 站接口调用记录</div>`;
      } else {
        const top8 = eps.slice(0, 8);
        const maxCnt = Math.max(1, ...top8.map((e) => Number(e.count || 0)));
        epList.innerHTML = top8.map((e) => {
          const method = String(e.method || "GET").toUpperCase();
          const path = String(e.path || "/");
          const cnt = Number(e.count || 0);
          const pct = Math.max(6, Math.round((cnt / maxCnt) * 100));
          return `
            <div class="bili-risk-ep-row">
              <div class="bili-risk-ep-meta">
                <span class="bili-risk-ep-left">
                  <span class="bili-risk-ep-method${method === "POST" ? " is-post" : ""}">${escapeHtml(method)}</span>
                  <span class="bili-risk-ep-path" title="${escapeHtml(path)}">${escapeHtml(path)}</span>
                </span>
                <span class="bili-risk-ep-count tabular">${escapeHtml(String(cnt))} 次</span>
              </div>
              <div class="bili-risk-ep-track"><div class="bili-risk-ep-fill" style="width:${pct}%"></div></div>
            </div>
          `;
        }).join("");
      }
    }
  }

  async function handleToggleBiliEmergencyReadOnly() {
    if (state.biliRiskBusy) return;
    const current = Boolean(state.status?.bili_risk?.emergency_read_only);
    const nextEnabled = !current;
    state.biliRiskBusy = true;
    renderBiliRiskCard(state.status?.bili_risk || {});
    try {
      await apiPost("breaker/reset", {
        action: "set_emergency_read_only",
        enabled: nextEnabled,
        reason: "控制台手动切换",
      });
      showToast(
        nextEnabled
          ? "已切入 B 站紧急只读模式（评论 / 私信 / 主动 @ 已冻结，看片读取正常）"
          : "已恢复 B 站正常读写模式",
        nextEnabled ? "warning" : "success",
        3600
      );
      await refreshAll(true);
    } catch (err) {
      showToast(extractErrorMessage(err, "切换 B 站紧急只读状态失败，请重试"), "error", 4000);
    } finally {
      state.biliRiskBusy = false;
      renderBiliRiskCard(state.status?.bili_risk || {});
    }
  }

  function renderRoleGateCard(rg) {
    const info = rg || {};
    const mode = String(info.gate_mode || "auto");
    const modePill = $("rg-mode-pill");
    modePill.textContent = labelGateMode(mode);
    modePill.className = `status-pill ${mode === "off" ? "pill-neutral" : "pill-info"}`;

    const silentPill = $("rg-silent-pill");
    silentPill.textContent = info.allow_silent_browse !== false ? "允许静默自刷" : "仅可分享时刷片";
    silentPill.className = info.allow_silent_browse !== false ? "mini-badge is-running" : "mini-badge";

    const wbPill = $("rg-writeback-pill");
    const rawCap = info.daily_activity_cap;
    const cap = (rawCap !== null && rawCap !== undefined && rawCap !== "" && Number.isFinite(Number(rawCap)))
      ? Math.floor(Number(rawCap))
      : 2;
    if (info.record_watch_to_companion === false) {
      wbPill.textContent = "未开启写回日常";
      wbPill.className = "mini-badge";
    } else if (cap === 0) {
      wbPill.textContent = "仅本地记录（不写陪伴日记）";
      wbPill.className = "mini-badge";
    } else if (cap < 0) {
      wbPill.textContent = `记忆+日程写回（${formatCapDisplay(cap)}/日）`;
      wbPill.className = "mini-badge is-running";
    } else {
      wbPill.textContent = `记忆+日程写回（≤${cap}条/日）`;
      wbPill.className = "mini-badge is-running";
    }

    const decisionToShow = state.roleGatePreview || info.last_decision || null;
    const mount = $("rg-preview-mount");
    if (decisionToShow && typeof decisionToShow === "object") {
      mount.innerHTML = renderRoleGateDecisionHtml(decisionToShow, Boolean(state.roleGatePreview));
    } else {
      mount.innerHTML = `<div class="dashed-box">点击右上角「试测此刻状态判断」，即时查看陪伴角色实时状态快照与门禁裁判结论（纯只读预演，不打扰聊天）。</div>`;
    }
  }

  function renderRoleGateDecisionHtml(dec, isLivePreview) {
    const snap = dec.snapshot_summary || {};
    const rs = snap.role_state || {};
    const lt = snap.local_time || {};
    const isCommentMode = String(dec.mode || "") === "comment_reply" || (dec.allow_reply !== undefined && dec.allow_browse === undefined);

    let verdictCls = "is-block";
    let verdictTitle = isCommentMode ? "此刻暂不适合回复评论区 @ 互动" : "此刻暂不适合刷视频";
    if (isCommentMode) {
      const allowReply = Boolean(dec.allow_reply);
      const maxReplies = Number(dec.max_replies_this_round || 0);
      if (allowReply) {
        verdictCls = "is-share";
        verdictTitle = maxReplies > 0
          ? `此刻适合回复 B 站评论区 @ / 留言（建议本轮最多 ${maxReplies} 条）`
          : "此刻适合回复 B 站评论区 @ / 留言";
      }
    } else {
      const allowBrowse = Boolean(dec.allow_browse);
      const allowShare = Boolean(dec.allow_share);
      const shareCount = Number(dec.share_count_hint || 0);
      if (allowBrowse && allowShare) {
        verdictCls = "is-share";
        verdictTitle = shareCount > 1
          ? `此刻适合刷视频并自然分享（建议本轮 ${shareCount} 条）`
          : "此刻适合刷视频并顺手分享（建议本轮 1 条）";
      } else if (allowBrowse) {
        verdictCls = "is-silent";
        verdictTitle = "此刻适合悄悄静默自刷（只看片不发消息打扰）";
      }
    }

    const timeParts = [lt.iso || lt.time || "", lt.weekday || "", lt.period || ""].filter(Boolean);
    const timeDisplay = timeParts.join(" · ") || "当前时刻";

    const stateChips = [];
    if (rs.energy !== undefined && rs.energy !== "") stateChips.push(`精力：${rs.energy}`);
    if (rs.busy !== undefined && rs.busy !== "") stateChips.push(`忙碌：${rs.busy}`);
    else if (rs.busy_level !== undefined && rs.busy_level !== "") stateChips.push(`忙碌：${rs.busy_level}`);
    if (rs.mood !== undefined && rs.mood !== "") stateChips.push(`心情：${rs.mood}`);
    if (rs.location !== undefined && rs.location !== "") stateChips.push(`位置：${rs.location}`);
    if (rs.sleep !== undefined && rs.sleep !== "") stateChips.push(`困倦：${rs.sleep}`);
    if (rs.presence !== undefined && rs.presence !== "") stateChips.push(`状态：${rs.presence}`);

    const sleepState = String(snap.sleep_execution_state || "").toLowerCase();
    const sleepText = sleepState === "sleeping"
      ? "睡眠执行中"
      : ((sleepState === "awake" || !sleepState) ? "清醒未睡" : sleepState);

    const leaseObj = snap.life_lease;
    const leaseText = leaseObj && typeof leaseObj === "object"
      ? `${leaseObj.activity || "占用中"}${leaseObj.locked_until ? `（至 ${leaseObj.locked_until}）` : ""}`
      : "无占用";

    const recentMsgMin = snap.minutes_since_last_user_msg;
    const chatRecency = (recentMsgMin !== null && recentMsgMin !== undefined && recentMsgMin !== "" && Number.isFinite(Number(recentMsgMin)))
      ? `${Math.round(Number(recentMsgMin))} 分钟前`
      : "暂无近期记录";

    const calPreview = Array.isArray(snap.calendar_preview) ? snap.calendar_preview : [];
    const moodKeywords = Array.isArray(dec.mood_keywords) ? dec.mood_keywords.filter(Boolean) : [];
    const providerDisplay = dec.provider_used ? resolveProviderDisplayName(dec.provider_used) : "零消耗规则";
    const quotaText = isCommentMode
      ? (dec.daily_reply_limit !== undefined ? `今日评论回复额度：${Number(dec.daily_replies_used ?? 0)} / ${formatCapDisplay(dec.daily_reply_limit)}` : "")
      : (dec.daily_share_limit !== undefined ? `今日分享额度：${Number(dec.daily_shares_used ?? 0)} / ${formatCapDisplay(dec.daily_share_limit)}` : "");
    const toneHint = String(dec.tone_hint || "").trim();

    const snapConnected = Boolean(snap.companion_connected);
    const snapshotBody = snapConnected
      ? `
        <div class="kv-list">
          <div class="kv-row">
            <span class="kv-label">角色与时间</span>
            <span class="kv-val">${escapeHtml(snap.role_name ? `${snap.role_name} · ` : "")}${escapeHtml(timeDisplay)}</span>
          </div>
          <div class="kv-row">
            <span class="kv-label">睡眠 / 活动占用</span>
            <span class="kv-val">${escapeHtml(sleepText)} · ${escapeHtml(leaseText)}</span>
          </div>
          <div class="kv-row">
            <span class="kv-label">日程与活动</span>
            <span class="kv-val">日程 ${Number(snap.calendar_count || 0)} 条 · 进行中活动 ${Number(snap.active_activities_count || 0)} 项</span>
          </div>
          <div class="kv-row">
            <span class="kv-label">聊天氛围</span>
            <span class="kv-val">${snap.foreground_busy ? "正在前台回复 · " : ""}${snap.quiet_hours_active ? "勿扰时段中 · " : ""}上次对话 ${escapeHtml(chatRecency)}</span>
          </div>
        </div>
        ${stateChips.length > 0 ? `<div class="rg-chips">${stateChips.map((c) => `<span class="chip">${escapeHtml(c)}</span>`).join("")}${rs.stale ? `<span class="status-pill pill-warning">状态快照较旧</span>` : ""}</div>` : ""}
        ${calPreview.length > 0 ? `
          <ul class="rg-cal-list">
            ${calPreview.map((item) => `<li>${escapeHtml(item.title || "日程")}${item.start ? `（${escapeHtml(item.start)}${item.end ? ` ~ ${escapeHtml(item.end)}` : ""}）` : ""}</li>`).join("")}
          </ul>
        ` : ""}
      `
      : `<div class="muted-text text-sm">当前未连接陪伴插件状态快照（按独立模式或门禁配置运行）。</div>`;

    return `
      <div class="rg-grid">
        <div class="rg-panel">
          <div class="rg-panel-head">
            <h5>陪伴角色实时状态快照</h5>
            <span class="mini-badge ${snapConnected ? "is-running" : ""}">${snapConnected ? `已同步${snap.companion_version ? ` v${escapeHtml(snap.companion_version)}` : ""}` : "独立模式"}</span>
          </div>
          ${snapshotBody}
        </div>

        <div class="rg-panel">
          <div class="rg-panel-head">
            <h5>${isCommentMode ? "评论区 @ 互动裁判判定" : "刷片门禁裁判判定"}</h5>
            <span class="status-pill ${isLivePreview ? "pill-info" : "pill-neutral"}">${isLivePreview ? "刚刚实时试测" : "最近一次记录"}</span>
          </div>
          <div class="rg-verdict-banner ${verdictCls}">
            <div class="rg-verdict-title">${escapeHtml(verdictTitle)}</div>
            <div class="rg-verdict-reason">${escapeHtml(dec.reason || "已完成状态评估")}</div>
          </div>
          <div class="rg-chips">
            <span class="chip">层级：${escapeHtml(labelGateTier(dec.tier))}</span>
            <span class="chip">下次复检：约 ${Number(dec.suggested_recheck_minutes || 90)} 分钟后</span>
            ${isCommentMode ? (toneHint ? `<span class="chip">建议语气：${escapeHtml(toneHint)}</span>` : "") : `<span class="chip">平台倾向：${escapeHtml(labelPlatformPref(dec.platform_preference))}</span>`}
            <span class="chip">裁判大脑：${escapeHtml(providerDisplay)}</span>
            ${quotaText ? `<span class="chip">${escapeHtml(quotaText)}</span>` : ""}
          </div>
          ${!isCommentMode && moodKeywords.length > 0 ? `
            <div class="rg-chips">
              <span class="muted-text text-xs" style="align-self:center">心境关键词：</span>
              ${moodKeywords.map((kw) => `<span class="rg-kw-chip"># ${escapeHtml(kw)}</span>`).join("")}
            </div>
          ` : ""}
        </div>
      </div>
    `;
  }

  function renderBreakers() {
    const list = Array.isArray(state.status?.breakers) ? state.status.breakers : [];
    const banner = $("breakers-banner");
    const ul = $("breakers-list");

    if (state.breakerTickTimer) {
      window.clearInterval(state.breakerTickTimer);
      state.breakerTickTimer = null;
    }

    if (list.length === 0) {
      banner.hidden = true;
      ul.innerHTML = "";
      return;
    }

    const paint = () => {
      ul.innerHTML = list.map((b) => {
        const keyLower = String(b.key || "").toLowerCase();
        const isDyBreaker = keyLower.includes("douyin") || keyLower.includes("browser");
        const keyLabel = keyLower.includes("bili")
          ? "哔哩哔哩"
          : (isDyBreaker ? "抖音" : "视频通道");
        const reason = b.reason || "触发临时频控保护";
        const rem = formatCountdown(b.remaining_s);
        const scopeNote = isDyBreaker
          ? " · 仅暂停抖音自动刷片与抖音私信，粘贴抖音链接看片、抖音热榜与 B 站不受影响"
          : "";
        return `<li><strong>${escapeHtml(keyLabel)}</strong>：${escapeHtml(reason)}（约 ${escapeHtml(rem)} 后自动恢复${escapeHtml(scopeNote)}）</li>`;
      }).join("");
    };

    banner.hidden = false;
    paint();
    state.breakerTickTimer = window.setInterval(() => {
      let anyLeft = false;
      for (const b of list) {
        if (Number(b.remaining_s) > 0) {
          b.remaining_s = Math.max(0, Number(b.remaining_s) - 1);
          if (b.remaining_s > 0) anyLeft = true;
        }
      }
      paint();
      if (!anyLeft) {
        window.clearInterval(state.breakerTickTimer);
        state.breakerTickTimer = null;
      }
    }, 1000);
  }

  /* ========================================================================
     9. Render: Guided 4-Step Editorial Wizard (private_companion style)
     ======================================================================== */

  function showWizardNotice(message, tone = "info") {
    const el = $("wiz-inline-notice");
    if (!el) return;
    const text = String(message || "").trim();
    if (!text) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    el.hidden = false;
    el.className = `wiz-notice${tone === "ok" ? " is-ok" : (tone === "warn" ? " is-warn" : "")}`;
    el.textContent = text;
  }

  function renderWizardIdentityCard() {
    const card = $("wiz-companion-identity-card");
    if (!card) return;
    const comp = state.status?.companion || {};
    const pt = state.taste?.active_persona_taste || {};
    const personaName = String(pt.persona_name || "").trim();
    const activeChatName = getActiveChatProviderLabel();
    const avatarChar = (personaName || (comp.detected ? "伴" : "视")).slice(0, 1);

    const headline = comp.detected
      ? `已联动陪伴插件${comp.version ? ` v${comp.version}` : ""}${personaName ? ` · 当前人格「${personaName}」` : ""}`
      : (personaName ? `当前对话人格「${personaName}」（独立模式）` : "独立视频陪伴模式（未检测到陪伴插件时也可完整使用）");

    card.innerHTML = `
      <div class="wiz-identity-avatar" aria-hidden="true">${escapeHtml(avatarChar)}</div>
      <div class="wiz-identity-copy">
        <div class="wiz-identity-title-row">
          <strong>${escapeHtml(headline)}</strong>
        </div>
        <div class="wiz-identity-meta">
          <span class="wiz-identity-chip is-ok">对话主模型：${escapeHtml(activeChatName)}</span>
          <span class="wiz-identity-chip">评论区回复与分享文案自动跟随主对话模型</span>
          <span class="wiz-identity-chip ${personaName ? "is-ok" : ""}">${personaName ? "视频喜好已按人格对齐" : "独立模式客观评分"}</span>
        </div>
      </div>
    `;
  }

  function populateWizardSlotSelects() {
    const providers = state.providers.chat_providers || [];
    const activeChatLabel = getActiveChatProviderLabel();
    const tasteSel = $("wiz-slot-taste");
    const pickSel = $("wiz-slot-pick");
    const tasteVal = String(getNested(state.config, "understanding.taste_provider_id", "") || "");
    const pickVal = String(getNested(state.config, "proactive.pick_provider_id", "") || "");

    const specs = [
      {
        sel: tasteSel,
        val: tasteVal,
        defaults: [
          { value: "", label: "同轮随视频大脑评价（默认）" },
          { value: "__chat__", label: "跟随当前对话模型二次精评", title: `跟随 AstrBot 当前对话模型二次精评（当前：${activeChatLabel}）` },
        ],
      },
      {
        sel: pickSel,
        val: pickVal,
        defaults: [
          { value: "", label: "关闭 · 仅规则初筛（默认）" },
          { value: "__chat__", label: "跟随当前对话模型按人格挑片", title: `跟随 AstrBot 当前对话模型按人格挑片（当前：${activeChatLabel}）` },
        ],
      },
    ];

    for (const s of specs) {
      if (!s.sel) continue;
      s.sel.innerHTML = "";
      for (const d of s.defaults) {
        const opt = document.createElement("option");
        opt.value = d.value;
        opt.textContent = d.label;
        if (d.title) opt.title = d.title;
        s.sel.appendChild(opt);
      }
      for (const p of providers) {
        const opt = document.createElement("option");
        opt.value = p.id;
        const base = formatProviderLabel(p) || "未命名模型";
        opt.textContent = p.is_active ? `${base} · 当前对话` : base;
        s.sel.appendChild(opt);
      }
      if (s.val && ![...s.sel.options].some((o) => o.value === s.val)) {
        const extra = document.createElement("option");
        extra.value = s.val;
        extra.textContent = s.val === "__chat__" ? "跟随当前对话模型" : s.val;
        extra.title = s.val === "__chat__" ? `跟随当前对话模型（${activeChatLabel}）` : s.val;
        s.sel.appendChild(extra);
      }
      s.sel.value = s.val;
    }

    const hintEl = $("wiz-slot-summary-hint");
    if (hintEl) {
      const tasteDesc = !tasteVal
        ? "同轮按人格评价（0 额外调用）"
        : (tasteVal === "__chat__" ? `二次精评（跟随 ${activeChatLabel}）` : `二次精评（${resolveProviderDisplayName(tasteVal)}）`);
      const pickDesc = !pickVal
        ? "规则初筛（0 额外调用）"
        : (pickVal === "__chat__" ? `人格挑片（跟随 ${activeChatLabel}）` : `人格挑片（${resolveProviderDisplayName(pickVal)}）`);
      hintEl.textContent = `当前：${tasteDesc} · ${pickDesc}`;
    }

    const disc = $("wiz-slot-disclosure");
    if (disc && !disc.dataset.userToggled && (tasteVal || pickVal)) {
      disc.open = true;
    }
  }

  async function handleWizardSlotChange(cfgPath, value, label) {
    const patch = {};
    setNested(patch, cfgPath, String(value || "").trim());
    try {
      const res = await apiPost("config", patch);
      if (res?.config) {
        applyQuickConfigResponse(patch, res.config, { refreshForm: true });
      } else {
        setNested(state.config || (state.config = {}), cfgPath, String(value || "").trim());
      }
      populateWizardSlotSelects();
      syncWizardStep2FromConfig();
      showWizardNotice(`已保存「${label}」设置，即刻生效。`, "ok");
      showToast(`已更新${label}`, "success", 2000);
    } catch (err) {
      populateWizardSlotSelects();
      showWizardNotice(err.message || "保存模型分工设置失败，请稍后重试。", "warn");
      showToast(err.message || "保存失败", "error");
    }
  }

  function renderWizardPersonaStrip() {
    const strip = $("wiz-persona-taste-strip");
    if (!strip) return;
    const pt = state.taste?.active_persona_taste || {};
    const personaName = String(pt.persona_name || "").trim();
    const profileText = String(pt.profile_text || "").trim();
    const aligned = Number(state.taste?.persona_aligned_count || 0);

    if (personaName || profileText) {
      const snippet = profileText.length > 180 ? `${profileText.slice(0, 180)}…` : profileText;
      strip.innerHTML = `
        <div class="wiz-persona-strip-head">
          <strong>当前生效人格品味 · ${escapeHtml(personaName || "陪伴角色")}</strong>
          <span class="mini-badge is-running">${aligned > 0 ? `已按人格对齐 ${aligned} 条` : "自动贴合角色喜好与雷区"}</span>
        </div>
        <p>${escapeHtml(snippet || "看完视频后会贴合她的性格与平时聊天偏好判断「超爱 / 喜欢 / 一般 / 不感冒」，而不是死板打分。")}</p>
      `;
    } else {
      strip.innerHTML = `
        <div class="wiz-persona-strip-head">
          <strong>当前人格品味参考</strong>
          <span class="mini-badge">独立模式 · 客观评分</span>
        </div>
        <p>暂未读取到陪伴角色人格档案时，会自动按画面质量、节奏与分区偏好客观打分；连上陪伴插件后立刻切换为人格化喜好评估。</p>
      `;
    }
  }

  function inferWizardMatchedPreset() {
    const biliQqMode = getNested(state.config, "proactive.bilibili_qq_share_mode", state.status?.config_summary?.bilibili_qq_share_mode || "smart_video_miniapp_link");
    const qqMode = getNested(state.config, "proactive.qq_share_mode", state.status?.config_summary?.qq_share_mode || "message_only");
    const dyMode = getNested(state.config, "proactive.douyin_share_mode", state.status?.config_summary?.douyin_share_mode || "off");
    const autoBrowse = Boolean(getNested(state.config, "proactive.auto_browse_enabled", state.status?.config_summary?.auto_browse_enabled || false));

    if (state.selectedPreset) return state.selectedPreset;
    if (autoBrowse && biliQqMode === "smart_video_miniapp_link" && dyMode === "card_and_message" && qqMode === "message_only") return "full_auto";
    if (!autoBrowse && dyMode === "card_only" && qqMode === "message_only" && biliQqMode === "smart_video_miniapp_link") return "card_dm_chat_qq";
    if (!autoBrowse && dyMode === "off" && biliQqMode === "off" && qqMode === "off") return "qq_watch_only";
    if (!autoBrowse && dyMode === "off" && biliQqMode === "smart_video_miniapp_link" && qqMode === "message_only") return "qq_smart_bili";
    return "";
  }

  const PRESET_SHORT_NAMES = {
    qq_watch_only: "QQ 轻体验",
    qq_smart_bili: "QQ 陪伴主力",
    card_dm_chat_qq: "跨端默契",
    full_auto: "全自动巡航",
  };

  function renderWizardStep3LiveSummary() {
    const box = $("wiz-step3-live-summary");
    if (!box) return;
    const biliQqMode = getNested(state.config, "proactive.bilibili_qq_share_mode", state.status?.config_summary?.bilibili_qq_share_mode || "smart_video_miniapp_link");
    const dyMode = getNested(state.config, "proactive.douyin_share_mode", state.status?.config_summary?.douyin_share_mode || "off");
    const autoBrowse = Boolean(getNested(state.config, "proactive.auto_browse_enabled", state.status?.config_summary?.auto_browse_enabled || false));
    const ciEnabled = Boolean(getNested(state.config, "comment_interact.enabled", state.status?.comment_interact?.enabled || false));
    const bindCount = Array.isArray(state.commentInteract.bindings) ? state.commentInteract.bindings.length : 0;
    const matched = inferWizardMatchedPreset();

    const tagText = matched
      ? `匹配预设 · ${PRESET_SHORT_NAMES[matched] || matched}`
      : "已自定义 · 保持现状不覆盖";
    const rhythmText = autoBrowse ? "空闲自主刷视频" : "仅发链接时看懂";
    const ciText = ciEnabled ? `已开启（${bindCount} 位熟人绑定）` : "已关闭（不发评论）";

    box.innerHTML = `
      <div class="wiz-live-summary-head">
        <strong>当前生效方案快照</strong>
        <span class="wiz-live-tag">${escapeHtml(tagText)}</span>
      </div>
      <dl class="wiz-live-facts">
        <div><dt>当前节奏</dt><dd>${escapeHtml(rhythmText)}</dd></div>
        <div><dt>B站发到QQ</dt><dd>${escapeHtml(labelBiliQqMode(biliQqMode))}</dd></div>
        <div><dt>B站@互动</dt><dd>${escapeHtml(ciText)}</dd></div>
        <div><dt>抖音私信</dt><dd>${escapeHtml(labelShareMode(dyMode))}</dd></div>
      </dl>
    `;
  }

  function renderWizardCommentInteractQuick() {
    const card = $("wiz-ci-quick-card");
    const ciCfg = (state.config && state.config.comment_interact) || {};
    const ciEnabled = Boolean(ciCfg.enabled !== undefined ? ciCfg.enabled : state.status?.comment_interact?.enabled);
    if (card) card.classList.toggle("is-on", ciEnabled);

    const toggleEl = $("wiz-toggle-comment-interact");
    if (toggleEl) toggleEl.checked = ciEnabled;

    const scopeSel = $("wiz-ci-scope");
    if (scopeSel) {
      scopeSel.value = String(ciCfg.reply_scope || state.commentInteract.status?.reply_scope || "all");
    }

    const modelHint = $("wiz-ci-model-hint");
    if (modelHint) {
      const explicitSlot = String(ciCfg.reply_provider_id || "").trim();
      const resolvedName = explicitSlot
        ? resolveProviderDisplayName(explicitSlot)
        : resolveCommentDefaultProviderLabel();
      modelHint.textContent = explicitSlot
        ? `指定模型：${resolvedName}`
        : `自动跟随对话主模型（${resolvedName}）`;
    }

    const targets = Array.isArray(state.commentInteract.companion_targets) && state.commentInteract.companion_targets.length > 0
      ? state.commentInteract.companion_targets
      : (Array.isArray(state.friends.companion_targets) ? state.friends.companion_targets : []);
    const targetSel = $("wiz-ci-bind-target");
    if (targetSel) {
      const prev = targetSel.value;
      targetSel.innerHTML = "";
      const ph = document.createElement("option");
      ph.value = "";
      ph.textContent = targets.length > 0 ? "选择对应的陪伴私聊对象…" : "暂未检测到已配对陪伴对象";
      targetSel.appendChild(ph);
      for (const t of targets) {
        const val = String(t.umo || t.id || "").trim();
        if (!val) continue;
        const opt = document.createElement("option");
        opt.value = val;
        opt.textContent = formatCompanionTargetOptionLabel(t);
        targetSel.appendChild(opt);
      }
      if (prev && [...targetSel.options].some((o) => o.value === prev)) {
        targetSel.value = prev;
      }
    }

    const pillsEl = $("wiz-ci-bindings-pills");
    const bindings = Array.isArray(state.commentInteract.bindings) ? state.commentInteract.bindings : [];
    if (pillsEl) {
      if (bindings.length === 0) {
        pillsEl.innerHTML = `<span class="muted-text text-xs">暂未绑定 B 站熟人——绑定后对方在 B 站 @ 她会自动认出并沿用私聊记忆（自动计入白名单）。</span>`;
      } else {
        pillsEl.innerHTML = bindings.map((b) => {
          const mid = String(b.bili_mid || "").trim();
          const who = String(b.resolved_label || b.user_label || b.companion_user_id || "陪伴好友").trim();
          return `
            <span class="wiz-bind-pill">
              <span>B站 UID ${escapeHtml(mid)} ↔ ${escapeHtml(who)}</span>
              <button type="button" class="wiz-bind-pill-x" data-wiz-unbind-mid="${escapeHtml(mid)}" title="解除绑定" aria-label="解除绑定">×</button>
            </span>
          `;
        }).join("");
      }
    }
  }

  async function handleWizardCiScopeChange(nextScope) {
    try {
      const patch = { comment_interact: { reply_scope: nextScope } };
      const res = await apiPost("config", patch);
      if (res?.config) {
        applyQuickConfigResponse(patch, res.config, { refreshForm: false });
      }
      const scopeName = nextScope === "whitelist" ? "仅白名单熟人" : (nextScope === "owner_only" ? "仅主人 UID" : "所有人");
      showWizardNotice(`已将 B 站评论区 @ 互动范围调整为「${scopeName}」。`, "ok");
      await loadCommentInteract(true);
    } catch (err) {
      renderWizardCommentInteractQuick();
      showWizardNotice(err.message || "保存互动范围失败", "warn");
      showToast(err.message || "保存失败", "error");
    }
  }

  async function handleWizardAddBinding() {
    const midInput = $("wiz-ci-bind-mid");
    const targetSel = $("wiz-ci-bind-target");
    const btn = $("btn-wiz-ci-bind-add");

    const biliMid = normalizeBiliMidClient(midInput?.value || "");
    if (!biliMid) {
      showWizardNotice("请粘贴有效的 B 站数字 UID 或个人空间链接（例如 https://space.bilibili.com/12345）。", "warn");
      showToast("请输入有效的 B 站 UID 或空间链接", "warning");
      return;
    }
    const targetVal = String(targetSel?.value || "").trim();
    if (!targetVal) {
      showWizardNotice("请先从右侧下拉框选择一位已配对的陪伴私聊对象。", "warn");
      showToast("请先选择对应的陪伴私聊对象", "warning");
      return;
    }

    const targets = Array.isArray(state.commentInteract.companion_targets) && state.commentInteract.companion_targets.length > 0
      ? state.commentInteract.companion_targets
      : (Array.isArray(state.friends.companion_targets) ? state.friends.companion_targets : []);
    const matched = targets.find((t) => String(t.umo || "") === targetVal || String(t.id || "") === targetVal);
    const existing = Array.isArray(state.commentInteract.bindings) ? state.commentInteract.bindings : [];

    const nextList = [];
    let replaced = false;
    for (const b of existing) {
      if (String(b.bili_mid || "").trim() === biliMid) {
        nextList.push({
          bili_mid: biliMid,
          companion_umo: matched?.umo || (targetVal.includes(":") ? targetVal : ""),
          companion_user_id: matched?.id || (!targetVal.includes(":") ? targetVal : ""),
          user_label: matched?.call_name || matched?.display_name || b.user_label || "",
          bili_name: b.bili_name || "",
          note: b.note || "",
        });
        replaced = true;
      } else {
        nextList.push({
          bili_mid: b.bili_mid,
          companion_umo: b.companion_umo || "",
          companion_user_id: b.companion_user_id || "",
          user_label: b.user_label || "",
          bili_name: b.bili_name || "",
          note: b.note || "",
        });
      }
    }
    if (!replaced) {
      nextList.push({
        bili_mid: biliMid,
        companion_umo: matched?.umo || (targetVal.includes(":") ? targetVal : ""),
        companion_user_id: matched?.id || (!targetVal.includes(":") ? targetVal : ""),
        user_label: matched?.call_name || matched?.display_name || "",
        bili_name: "",
        note: "",
      });
    }

    if (btn) btn.disabled = true;
    try {
      const patch = { comment_interact: { whitelist_bindings: nextList } };
      const res = await apiPost("config", patch);
      if (res?.config) {
        applyQuickConfigResponse(patch, res.config, { refreshForm: false });
      }
      if (midInput) midInput.value = "";
      const who = matched?.call_name || matched?.display_name || "陪伴好友";
      showWizardNotice(`已将 B 站 UID ${biliMid} 与「${who}」绑定并自动加入白名单！`, "ok");
      showToast(`已绑定 B 站 UID ${biliMid} ↔ ${who}`, "success");
      await loadCommentInteract(true);
    } catch (err) {
      showWizardNotice(err.message || "绑定保存失败，请检查输入。", "warn");
      showToast(err.message || "保存绑定失败", "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function handleWizardRemoveBinding(biliMid) {
    await handleRemoveBinding(biliMid);
    showWizardNotice(`已解除 B 站 UID ${biliMid} 的陪伴私聊绑定。`, "info");
  }

  function renderWizardStep4() {
    const st = state.status || {};
    const comp = st.companion || {};
    const mem = st.memory || {};
    const cl = st.checklist || {};
    const bindCount = Array.isArray(state.commentInteract.bindings) ? state.commentInteract.bindings.length : 0;
    const ciEnabled = Boolean(getNested(state.config, "comment_interact.enabled", st.comment_interact?.enabled || false));
    const pendingWl = Number(st.watchlist_pending_count ?? state.watchlistPendingCount ?? 0);
    const activeChatName = getActiveChatProviderLabel();

    const ecoEl = $("wiz-eco-grid");
    if (ecoEl) {
      const cards = [
        {
          title: "陪伴插件联动",
          tone: comp.detected ? "is-ok" : "is-warn",
          pill: comp.detected ? `已联动 · ${Number(comp.paired_count || 0)} 位对象` : "独立模式",
          desc: comp.detected
            ? `已连接 private_companion${comp.version ? ` v${comp.version}` : ""}，共享作息门禁、人格喜好与日记写回。`
            : "当前未检测到陪伴插件，依然可独立看视频、记口味与 QQ 分享。",
          btnLabel: "查看总览 →",
          jumpTab: "overview",
        },
        {
          title: "待看备忘录",
          tone: pendingWl > 0 ? "is-ok" : "",
          pill: pendingWl > 0 ? `${pendingWl} 条待看` : "随时可添加",
          desc: "聊天里随口安利或在面板添加的 B 站/抖音链接与主题，她空闲刷视频时会优先挑来看。",
          btnLabel: "管理待看 →",
          jumpTab: "taste",
        },
        {
          title: "中文回忆检索与主题卡",
          tone: mem.fts5_enabled ? "is-ok" : "",
          pill: mem.fts5_enabled ? `检索就绪 · ${Number(mem.topic_count || 0)} 张主题卡` : "标准检索",
          desc: "看过的视频会自动进入本地中文全文记忆库，支持置顶、按主题汇总与聊天自然回想。",
          btnLabel: "去试看台与记忆 →",
          jumpTab: "sandbox",
        },
        {
          title: "B 站 @ 陪伴白名单",
          tone: bindCount > 0 ? "is-ok" : (ciEnabled ? "is-warn" : ""),
          pill: bindCount > 0 ? `已绑定 ${bindCount} 位熟人` : (ciEnabled ? "未绑定熟人" : "按需开启"),
          desc: `回复自动跟随当前对话主模型（${activeChatName}），熟人 @ 她时自动识别并写回私聊记忆。`,
          btnLabel: "管理 @ 互动 →",
          jumpTab: "taste",
        },
      ];
      ecoEl.innerHTML = cards.map((c) => `
        <li class="wiz-eco-card ${c.tone}">
          <div class="wiz-eco-head">
            <span class="wiz-eco-title"><span class="wiz-eco-dot ${c.tone}"></span>${escapeHtml(c.title)}</span>
            <span class="wiz-eco-pill ${c.tone}">${escapeHtml(c.pill)}</span>
          </div>
          <p class="wiz-eco-desc">${escapeHtml(c.desc)}</p>
          <div class="wiz-eco-foot">
            <button type="button" class="btn btn-ghost btn-xs" data-wiz-jump-tab="${escapeHtml(c.jumpTab)}">${escapeHtml(c.btnLabel)}</button>
          </div>
        </li>
      `).join("");
    }

    const finEl = $("wiz-finish-banner");
    if (finEl) {
      const checks = [
        { label: "视频账号", ok: Boolean(cl.account_ready) },
        { label: "视频大脑", ok: Boolean(cl.model_ready) },
        { label: "分享方案", ok: Boolean(cl.share_ready) },
        { label: "只读验收", ok: Boolean(state.roleGatePreview || state.wizardVerified.watch || state.wizardVerified.selftest) },
      ];
      const doneCnt = checks.filter((x) => x.ok).length;
      const allCoreReady = Boolean(cl.account_ready && cl.model_ready && cl.share_ready);
      finEl.classList.toggle("is-pending", !allCoreReady);
      finEl.innerHTML = `
        <div>
          <strong>${allCoreReady ? "核心准备已全部就绪 · 可以安心开始一起刷视频啦" : `已完成 ${doneCnt} / 4 项准备 · 剩余项随时可以回来补齐`}</strong>
          <p class="muted-text text-xs">你刚才做出的每一步选择和主题配色都已自动保存，不会丢失。</p>
        </div>
        <div class="wiz-finish-pills">
          ${checks.map((c) => `<span class="check-pill ${c.ok ? "is-done" : "is-todo"}">${c.ok ? "✓" : "○"} ${escapeHtml(c.label)}</span>`).join("")}
        </div>
      `;
    }
  }

  function renderWizard() {
    const st = state.status || {};
    const cl = st.checklist || {};
    const dy = st.accounts?.douyin || {};
    const bili = st.accounts?.bilibili || {};
    const dyPlat = st.platforms?.douyin || {};

    // Honest 4-step completion predicates + real ✓ checkmark swap
    const stepDone = {
      1: Boolean(cl.account_ready && cl.model_ready),
      2: Boolean(state.wizardVisited.has(2) || state.wizardStep > 2),
      3: Boolean(cl.share_ready),
      4: Boolean(state.roleGatePreview || state.wizardVerified.watch || state.wizardVerified.selftest),
    };
    [1, 2, 3, 4].forEach((n) => {
      const pill = $(`step-pill-${n}`);
      if (!pill) return;
      const done = Boolean(stepDone[n]);
      pill.classList.toggle("is-completed", done);
      const numEl = pill.querySelector(".step-num");
      if (numEl) {
        const orig = numEl.dataset.stepNum || `0${n}`;
        numEl.textContent = done ? "✓" : orig;
      }
    });

    const readinessChip = $("wiz-readiness-chip");
    if (readinessChip) {
      const coreReadyCnt = [
        Boolean(cl.account_ready),
        Boolean(cl.model_ready),
        Boolean(cl.share_ready),
        Boolean(cl.friend_ready || st.companion?.detected),
      ].filter(Boolean).length;
      readinessChip.textContent = coreReadyCnt === 4
        ? "核心准备 4 / 4 · 已就绪"
        : `核心准备 ${coreReadyCnt} / 4 已就绪`;
      readinessChip.classList.toggle("is-ok", coreReadyCnt === 4);
    }

    // Step 1 Companion Identity Card + Douyin/Bilibili cards + Optional LLM Slots
    renderWizardIdentityCard();
    populateWizardSlotSelects();

    const dyView = formatDouyinAccountView(dy);
    const dyState = $("wiz-dy-state");
    dyState.className = dyView.pillCls;
    dyState.textContent = dyView.pillText;
    renderAvatar($("wiz-dy-avatar"), dy.avatar, dyView.avatarFallback);
    $("wiz-dy-name").textContent = dyView.wizardName;
    $("wiz-dy-desc").textContent = dyView.wizardStatus;
    $("btn-wiz-dy-qr").textContent = dyView.loggedIn ? "重新登录" : "用抖音扫码登录";
    const wizDyLogoutBtn = $("btn-wiz-dy-logout");
    wizDyLogoutBtn.hidden = !dyView.loggedIn;
    wizDyLogoutBtn.disabled = Boolean(state.logoutInFlight.douyin);
    wizDyLogoutBtn.textContent = state.logoutInFlight.douyin ? "退出中…" : "退出登录";

    const biliState = $("wiz-bili-state");
    biliState.className = `status-pill ${bili.logged_in ? "pill-success" : "pill-neutral"}`;
    biliState.textContent = bili.logged_in ? "已连接" : "未连接";
    renderAvatar($("wiz-bili-avatar"), bili.avatar, bili.nickname || "B");
    $("wiz-bili-name").textContent = bili.logged_in ? (bili.nickname || "B站已登录账号") : "暂未登录 B 站";
    const wizLvl = $("wiz-bili-level");
    if (bili.logged_in && Number(bili.level) > 0) {
      wizLvl.textContent = `LV${Number(bili.level)}`;
      wizLvl.hidden = false;
    } else {
      wizLvl.hidden = true;
    }
    $("wiz-bili-desc").textContent = bili.logged_in
      ? (bili.status_text || "已登录 · 用于高清视频 / AI 字幕 / 热门刷片与防风控（分享均在 QQ 进行）")
      : "B 站账号登录（用于高清视频 / AI 字幕 / 热门刷片与防风控，分享均在 QQ 进行）";
    $("btn-wiz-bili-qr").textContent = bili.logged_in ? "重新扫码" : "用哔哩哔哩扫码登录";
    $("btn-wiz-bili-logout").hidden = !bili.logged_in;

    // Step 2 Role Gate quick selector & Douyin DM toggle
    const rgMode = String(getNested(state.config, "role_gate.gate_mode", st.role_gate?.gate_mode || "auto"));
    const rgProv = String(getNested(state.config, "role_gate.judge_provider_id", st.role_gate?.judge_provider_id || ""));
    $("wiz-rg-mode").value = rgMode;
    populateJudgeProviderSelects();
    const wizRgProv = $("wiz-rg-provider");
    if (wizRgProv && wizRgProv.dataset.userEdited !== "1") {
      wizRgProv.value = rgProv;
    }
    const rgHint = $("wiz-rg-summary-hint");
    if (rgHint) {
      const provText = rgProv ? resolveProviderDisplayName(rgProv) : "自动复用陪伴轻量模型";
      const dec = resolveLiveDecisionRuntimeState();
      rgHint.textContent = dec.active && dec.scenes.has("role_gate")
        ? `当前：${labelGateMode(rgMode)} · 优先由决策模型（${dec.label}）极速判定，异常回退 ${provText}`
        : `当前：${labelGateMode(rgMode)} · ${provText}`;
    }
    const rgDisc = $("wiz-rg-disclosure");
    if (rgDisc && !rgDisc.dataset.userToggled && (rgProv || rgMode !== "auto")) {
      rgDisc.open = true;
    }

    $("toggle-wiz-dy-dm").checked = Boolean(dyPlat.enabled);
    const dyDisc = $("wiz-douyin-disclosure");
    if (dyDisc && !dyDisc.dataset.userToggled && Boolean(dyPlat.enabled)) {
      dyDisc.open = true;
    }

    const qqBadge = $("wiz-qq-companion-badge");
    if (st.companion?.detected) {
      qqBadge.className = "status-pill pill-success";
      qqBadge.textContent = `已联动 · ${Number(st.companion.paired_count || 0)} 位对象`;
    } else {
      qqBadge.className = "status-pill pill-info";
      qqBadge.textContent = "QQ 默认通路";
    }

    renderProviderCards();
    renderWizardPersonaStrip();
    syncWizardStep2FromConfig();
    renderFriendPanels();
    syncWizardStep3FromConfig();
    renderWizardStep4();
    updateThemeSwitcherUi(state.themeChoice, resolveEffectiveTheme(state.themeChoice));
  }

  function syncWizardStep2FromConfig() {
    const cfg = state.config || {};
    const autoBrowse = Boolean(getNested(cfg, "proactive.auto_browse_enabled", state.status?.config_summary?.auto_browse_enabled || false));
    const gateMode = String(getNested(cfg, "role_gate.gate_mode", state.status?.role_gate?.gate_mode || "auto"));
    const gateOn = gateMode !== "off";
    const silentBrowse = Boolean(getNested(cfg, "role_gate.allow_silent_browse", true)) && !Boolean(getNested(cfg, "role_gate.browse_only_when_shareable", false));
    const writeback = Boolean(getNested(cfg, "role_gate.record_watch_to_companion", true));
    const rawCap = getNested(cfg, "role_gate.daily_activity_cap", state.status?.role_gate?.daily_activity_cap);
    const activityCap = (rawCap !== null && rawCap !== undefined && rawCap !== "" && Number.isFinite(Number(rawCap)))
      ? Math.floor(Number(rawCap))
      : 2;
    const useStt = getNested(cfg, "understanding.use_stt_fallback", state.status?.model?.use_stt_fallback) !== false;
    const adFilter = getNested(cfg, "understanding.enable_ad_filter", true) !== false;
    const tasteSlot = String(getNested(cfg, "understanding.taste_provider_id", "") || "");
    const pickSlot = String(getNested(cfg, "proactive.pick_provider_id", "") || "");

    const pairs = [
      ["wiz-toggle-auto-browse", "auto_browse", autoBrowse],
      ["wiz-toggle-role-gate", "role_gate", gateOn],
      ["wiz-toggle-silent-browse", "silent_browse", silentBrowse],
      ["wiz-toggle-companion-writeback", "companion_writeback", writeback],
      ["wiz-toggle-stt", "stt_fallback", useStt],
      ["wiz-toggle-ad-filter", "ad_filter", adFilter],
    ];
    for (const [id, cardKey, checked] of pairs) {
      const el = $(id);
      if (el) el.checked = Boolean(checked);
      const card = document.querySelector(`[data-guide-card="${cardKey}"]`);
      if (card) card.classList.toggle("is-on", Boolean(checked));
      const stateBadge = document.querySelector(`[data-guide-state="${cardKey}"]`);
      if (stateBadge) stateBadge.textContent = checked ? "已开启" : "已关闭";
    }

    const listEl = $("wiz-step2-consequence-list");
    if (listEl) {
      const tasteDesc = !tasteSlot
        ? "随视频大脑同轮按人格判断喜好（0 额外调用）"
        : (tasteSlot === "__chat__" ? "由当前对话主模型二次精评喜好" : `由指定模型（${resolveProviderDisplayName(tasteSlot)}）二次精评喜好`);
      const pickDesc = !pickSlot
        ? "刷视频前采用规则与分区初筛（0 额外开销）"
        : (pickSlot === "__chat__" ? "刷视频前由当前对话主模型按人格挑片" : `刷视频前由指定模型（${resolveProviderDisplayName(pickSlot)}）按人格挑片`);
      const lines = [
        autoBrowse
          ? "【自己刷视频】已开启：空闲时她会自己逛视频，挑到真心觉得好看的视频再按真人节奏分享到 QQ。"
          : "【自己刷视频】已关闭：她平时不会在后台自己逛视频，只在你发链接给她时立刻看懂陪你聊。",
        gateOn
          ? "【作息门禁】已开启：刷视频或回评论区 @ 前先看陪伴角色此刻状态，睡觉、上课或忙碌时会自动忍住。"
          : "【作息门禁】已关闭：不会检查角色此刻有没有空，只按固定时间直接刷视频。",
        silentBrowse
          ? "【静默自刷】已开启：你忙或免打扰时她也能自己悄悄看 1 条并记在脑子里，不发消息打扰你。"
          : "【静默自刷】已关闭：只有在能直接发消息分享给你的时段才会打开视频。",
        writeback
          ? (activityCap < 0
            ? "【陪伴日记】已开启：高分好视频（≥6.5 分、非广告）会记进陪伴插件的日常活动与日记（每日条数不限）。"
            : (activityCap > 0
              ? `【陪伴日记】已开启：高分好视频（≥6.5 分、非广告）会记进陪伴插件的日常活动与日记（每天最多 ${formatCapDisplay(activityCap)} 条）。`
              : "【陪伴日记】已设每日上限 0 条：当前仅本地记录，不会写入陪伴插件的日常日记。"))
          : "【陪伴日记】已关闭：观看记录只留在本插件里，不会进入陪伴插件的日常日记。",
        useStt
          ? "【语音转文字】已开启：视觉模型听不到声音且视频没字幕时，自动把口播转成文字，不对着画面瞎猜。"
          : "【语音转文字】已关闭：遇到无字幕视频时，仅靠关键帧截图与简介理解。",
        adFilter
          ? "【广告过滤】已开启：恰饭推广段会被剥离，整条纯广告直接跳过不分享、不污染口味。"
          : "【广告过滤】已关闭：推广和带货视频也会按普通视频看完。",
        `【人格喜好与挑片】${tasteDesc}；${pickDesc}。`,
      ];
      listEl.innerHTML = lines.map((line) => `<li>${escapeHtml(line)}</li>`).join("");
    }
  }

  async function handleWizardQuickToggle(patch, toastText, checkboxEl) {
    if (checkboxEl) checkboxEl.disabled = true;
    try {
      const res = await apiPost("config", patch);
      if (res?.config) {
        applyQuickConfigResponse(patch, res.config, { refreshForm: true });
      } else {
        state.config = state.config || {};
        for (const [sec, fields] of Object.entries(patch || {})) {
          if (fields && typeof fields === "object") {
            for (const [k, v] of Object.entries(fields)) {
              setNested(state.config, `${sec}.${k}`, v);
            }
          }
        }
      }
      if (checkboxEl) checkboxEl.disabled = false;
      syncWizardStep2FromConfig();
      syncWizardStep3FromConfig();
      if (toastText) {
        showWizardNotice(toastText, "ok");
        showToast(toastText, "success", 2200);
      }
      await refreshAll(true);
    } catch (err) {
      if (checkboxEl) {
        checkboxEl.checked = !checkboxEl.checked;
        checkboxEl.disabled = false;
      }
      syncWizardStep2FromConfig();
      syncWizardStep3FromConfig();
      showWizardNotice(err.message || "保存引导开关失败", "warn");
      showToast(err.message || "保存引导开关失败", "error");
    } finally {
      if (checkboxEl) checkboxEl.disabled = false;
    }
  }

  async function handleWizardQuickSelftest() {
    const btn = $("btn-wiz-selftest");
    const mount = $("wiz-selftest-result");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "体检中…";
    }
    if (mount) {
      mount.hidden = false;
      mount.innerHTML = `<div class="muted-text text-xs">正在检查双平台与视频大脑…</div>`;
    }
    try {
      const res = await apiPost("test/selftest", {}, 60000);
      const checks = Array.isArray(res?.checks) ? res.checks : [];
      state.wizardVerified.selftest = true;
      if (mount) {
        mount.innerHTML = `
          <div class="consequence-box">
            <div class="consequence-box-title">${escapeHtml(res?.summary_text || "全链路体检完成")}</div>
            ${checks.length > 0 ? `<ul class="consequence-list">${checks.map((c) => `<li>${c.ok ? "✓" : "!"} ${escapeHtml(c.name || "检查项")}：${escapeHtml(c.detail || (c.ok ? "正常" : "异常"))}</li>`).join("")}</ul>` : ""}
          </div>
        `;
      }
      renderWizard();
      showWizardNotice(res?.summary_text || "一键全链路体检完成！", "ok");
      showToast("一键体检完成", "success", 2000);
    } catch (err) {
      if (mount) {
        mount.innerHTML = `<div class="muted-text text-xs">${escapeHtml(err.message || "体检未完成，请稍后重试")}</div>`;
      }
      showWizardNotice(err.message || "体检未完成，请稍后重试。", "warn");
      showToast(err.message || "体检失败", "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "运行一键体检";
      }
    }
  }

  function renderProviderCards() {
    const grid = $("provider-cards-grid");
    if (!grid) return;

    const currentVisionId = String(
      getNested(state.config, "understanding.vision_provider_id", state.status?.model?.vision_provider_id || "")
    ).trim();
    const activeId = String(
      state.providers.active_chat_provider_id || state.status?.model?.active_provider_id || ""
    ).trim();
    const providers = Array.isArray(state.providers.chat_providers) ? state.providers.chat_providers : [];

    const selectedObj = currentVisionId
      ? providers.find((p) => p.id === currentVisionId) || null
      : null;
    const effectiveObj = selectedObj
      || providers.find((p) => p.id === activeId || p.is_active)
      || null;

    const isAuto = !currentVisionId;
    const displayName = isAuto
      ? "自动跟随当前聊天大脑"
      : (selectedObj ? formatProviderLabel(selectedObj) : currentVisionId);
    const mods = (Array.isArray(effectiveObj?.modalities) ? effectiveObj.modalities : [])
      .map(labelModality)
      .filter(Boolean);
    const uniqueMods = [...new Set(mods)];

    const badges = [];
    if (isAuto) badges.push(`<span class="badge-active">省心默认</span>`);
    if (effectiveObj?.recommended) badges.push(`<span class="badge-rec">推荐看视频</span>`);
    if (!isAuto && effectiveObj?.is_active) badges.push(`<span class="badge-active">当前对话中</span>`);
    for (const m of uniqueMods) {
      badges.push(`<span class="badge-mod">${escapeHtml(m)}</span>`);
    }

    let explainText = "";
    if (isAuto) {
      const activeName = resolveProviderDisplayName(activeId) || getActiveChatProviderLabel() || "系统默认模型";
      explainText = `当前自动使用「${activeName}」，与日常对话保持一致，省心免折腾。`;
    } else if (selectedObj) {
      explainText = selectedObj.recommended
        ? "支持直接理解视频画面或音轨，看视频效果更佳。"
        : "若不支持原生视频，将自动切换关键帧截图与字幕/语音转写。";
    } else {
      explainText = "已使用自定义指定模型；如需更换，可从右侧下拉框挑选其他模型。";
    }

    const optHtml = buildGroupedVisionOptionsHtml(currentVisionId, "自动跟随当前聊天大脑（省心默认）", true);

    const nameEl = $("wiz-vision-active-name");
    const countEl = $("wiz-vision-count-pill");
    const badgesEl = $("wiz-vision-active-badges");
    const explainEl = $("wiz-vision-active-explain");
    const sel = $("wiz-vision-provider-select");

    if (nameEl) nameEl.textContent = displayName;
    if (countEl) {
      if (providers.length > 0) {
        countEl.textContent = `共 ${providers.length} 个模型可选`;
        countEl.hidden = false;
      } else {
        countEl.hidden = true;
      }
    }
    if (badgesEl) badgesEl.innerHTML = badges.join("");
    if (explainEl) explainEl.textContent = explainText;
    if (sel) {
      sel.innerHTML = optHtml;
      sel.value = currentVisionId;
    }
  }

  function getCompanionCandidatePool() {
    if (Array.isArray(state.friends.companion_targets) && state.friends.companion_targets.length > 0) {
      return state.friends.companion_targets;
    }
    if (Array.isArray(state.commentInteract.companion_targets) && state.commentInteract.companion_targets.length > 0) {
      return state.commentInteract.companion_targets;
    }
    return [];
  }

  function isCompanionTargetAuthorized(target) {
    if (!target || typeof target !== "object") return false;
    return target.proactive_authorized !== false && target.auth_status !== "proactive_denied";
  }

  function matchCompanionCandidate(candidates, configuredId) {
    const cid = String(configuredId || "").trim();
    if (!cid) return null;
    return candidates.find((c) => String(c.id || "").trim() === cid || String(c.umo || "").trim() === cid) || null;
  }

  function renderCompanionTargetsPicker() {
    const box = $("cfg-companion-targets-box");
    if (!box) return;
    const modePill = $("cfg-companion-targets-mode-pill");
    const autoRow = $("cfg-companion-auto-row");
    const autoCb = $("cfg-companion-targets-auto");
    const invalidEl = $("cfg-companion-invalid-alert");
    const listEl = $("cfg-companion-targets-list");
    const effBox = $("cfg-companion-effective-box");
    const effText = $("cfg-companion-effective-summary");

    const candidates = getCompanionCandidatePool();
    const selectedIds = normalizeCompanionTargetIdList(state.settingsCompanionTargets);
    const isAutoMode = selectedIds.length === 0;

    const preferInput = document.querySelector('#settings-form [data-cfg="companion.prefer_private_companion"]');
    const preferCompanion = preferInput
      ? Boolean(preferInput.checked)
      : Boolean(getNested(state.config, "companion.prefer_private_companion", true));
    const companionConnected = Boolean(
      state.status?.companion?.detected
      ?? state.companionShareSummary?.companion_connected
      ?? (candidates.length > 0)
    );

    if (autoCb) autoCb.checked = isAutoMode;
    if (autoRow) autoRow.classList.toggle("is-active", isAutoMode);
    if (modePill) {
      if (!preferCompanion) {
        modePill.textContent = "独立兜底模式";
        modePill.className = "status-pill pill-neutral";
      } else if (isAutoMode) {
        modePill.textContent = "自动发现（仅已授权）";
        modePill.className = "status-pill pill-success";
      } else {
        modePill.textContent = `已手动指定 ${selectedIds.length} 位`;
        modePill.className = "status-pill pill-info";
      }
    }

    // 1. Invalid / unauthorized configured targets warning banner
    const invalidItems = [];
    if (!isAutoMode) {
      if (state.companionTargetsLoaded || candidates.length > 0) {
        for (const cid of selectedIds) {
          const hit = matchCompanionCandidate(candidates, cid);
          if (!hit) {
            invalidItems.push({
              id: cid,
              id_masked: maskIdentifierClient(cid),
              label: "未知会话",
              reason: "not_in_candidates",
            });
          } else if (!isCompanionTargetAuthorized(hit)) {
            invalidItems.push({
              id: cid,
              id_masked: String(hit.id_masked || "").trim() || maskIdentifierClient(hit.id || cid),
              label: sanitizeReadableTargetName(hit),
              reason: "proactive_denied",
            });
          }
        }
      } else if (Array.isArray(state.companionShareSummary?.invalid_configured_targets)) {
        for (const inv of state.companionShareSummary.invalid_configured_targets) {
          const cid = String(inv.id || "").trim();
          if (!cid || !selectedIds.includes(cid)) continue;
          invalidItems.push({
            id: cid,
            id_masked: String(inv.id_masked || "").trim() || maskIdentifierClient(cid),
            label: sanitizeReadableTargetName(inv),
            reason: String(inv.reason || "not_in_candidates"),
          });
        }
      }
    }

    if (invalidEl) {
      if (invalidItems.length === 0) {
        invalidEl.hidden = true;
        invalidEl.innerHTML = "";
      } else {
        invalidEl.hidden = false;
        const chipsHtml = invalidItems.map((inv) => {
          const reasonLabel = inv.reason === "proactive_denied" ? "已撤销主动联系授权" : "已不在当前私聊候选";
          const disp = inv.label && inv.label !== "未知会话"
            ? `${inv.label}（${inv.id_masked} · ${reasonLabel}）`
            : `${inv.id_masked}（${reasonLabel}）`;
          return `<span class="companion-invalid-chip"><span>${escapeHtml(disp)}</span><button type="button" class="companion-invalid-rm" data-remove-companion-target="${escapeHtml(inv.id)}" title="移除此异常目标" aria-label="移除此异常目标">×</button></span>`;
        }).join("");
        invalidEl.innerHTML = `
          <div class="companion-invalid-head">
            <strong>检测到 ${invalidItems.length} 个已勾选目标当前无法接收主动分享（投递时会被安全跳过）</strong>
            <button type="button" class="btn btn-secondary btn-xs" data-remove-all-invalid-companion="1">一键移除异常目标</button>
          </div>
          <div class="companion-invalid-chips">${chipsHtml}</div>
        `;
      }
    }

    // 2. Candidate cards grid
    if (listEl) {
      if (candidates.length === 0) {
        const msg = state.companionTargetsLoading
          ? "正在读取已配对的陪伴私聊对象…"
          : (state.companionTargetsLoaded
            ? "暂未从陪伴插件发现可用的私聊会话（请确认陪伴插件已启用并完成好友私聊配对，再点右上角「刷新对象」）。"
            : "正在准备读取已配对的陪伴私聊对象…");
        listEl.innerHTML = `<div class="muted-text text-xs">${escapeHtml(msg)}</div>`;
      } else {
        const sortedCandidates = [...candidates].sort((a, b) => {
          const authDiff = Number(isCompanionTargetAuthorized(b)) - Number(isCompanionTargetAuthorized(a));
          if (authDiff !== 0) return authDiff;
          return Number(b.is_core === true) - Number(a.is_core === true);
        });
        listEl.innerHTML = sortedCandidates.map((t) => {
          const tid = String(t.id || t.umo || "").trim();
          const maskedId = String(t.id_masked || "").trim() || maskIdentifierClient(t.id || t.umo);
          const name = sanitizeReadableTargetName(t);
          const plat = labelPlatform(t.platform);
          const role = String(t.role_name || "").trim();
          const isAuth = isCompanionTargetAuthorized(t);
          const isCore = t.is_core === true;
          const isSelected = selectedIds.some((cid) => cid === tid || (t.umo && cid === String(t.umo).trim()));
          const disableCheck = !isAuth && !isSelected;

          const subText = !isAuth
            ? "陪伴插件未授权主动联系，主动分享会自动安全跳过"
            : (role ? `陪伴角色：${role}` : `${plat}私聊会话`);
          const authBadge = isAuth
            ? `<span class="mini-badge is-running">已授权</span>`
            : `<span class="mini-badge is-warn">未授权主动联系</span>`;
          const tierBadge = isCore
            ? `<span class="mini-badge is-core">CORE · 核心主人</span>`
            : `<span class="mini-badge">普通</span>`;

          return `
            <label class="companion-target-card ${isSelected ? "is-selected" : ""} ${!isAuth ? "is-denied" : ""} ${disableCheck ? "is-disabled" : ""}">
              <span class="companion-target-main">
                <input type="checkbox" data-companion-target-cb="${escapeHtml(tid)}" ${isSelected ? "checked" : ""} ${disableCheck ? "disabled" : ""}>
                <span class="companion-target-info">
                  <span class="companion-target-name-row">
                    <span class="companion-target-name">${escapeHtml(name)}</span>
                    <span class="companion-id-mask">${escapeHtml(plat)} · ${escapeHtml(maskedId || "***")}</span>
                  </span>
                  <span class="companion-target-sub ${!isAuth ? "is-warn-note" : ""}">${escapeHtml(subText)}</span>
                </span>
              </span>
              <span class="companion-target-badges">${tierBadge}${authBadge}</span>
            </label>
          `;
        }).join("");
      }
    }

    // 3. Read-only live effective share targets summary
    if (effBox && effText) {
      if (!preferCompanion) {
        effBox.classList.add("is-warn");
        effText.innerHTML = `<span>已关闭「优先配合陪伴插件发送」——主动分享将绕过陪伴插件，改走本插件独立兜底配置。</span>`;
      } else if (!companionConnected && candidates.length === 0) {
        effBox.classList.remove("is-warn");
        effText.innerHTML = `<span class="muted-text">暂未检测到陪伴插件活跃候选，连接陪伴插件后将自动展示实际生效对象。</span>`;
      } else {
        let effectiveList = [];
        if (isAutoMode) {
          effectiveList = candidates.filter((t) => isCompanionTargetAuthorized(t));
        } else {
          for (const cid of selectedIds) {
            const hit = matchCompanionCandidate(candidates, cid);
            if (hit && isCompanionTargetAuthorized(hit)) {
              effectiveList.push(hit);
            }
          }
        }
        effectiveList.sort((a, b) => Number(b.is_core === true) - Number(a.is_core === true));

        if (effectiveList.length === 0) {
          effBox.classList.add("is-warn");
          const zeroMsg = !state.companionTargetsLoaded && !isAutoMode
            ? "正在核对已勾选对象的授权状态…"
            : (isAutoMode
              ? "当前无已授权主动联系的私聊对象——不会向任何人主动发送视频分享（请在陪伴插件中为主人开启主动联系授权）。"
              : "已勾选的对象均未授权或不在当前候选中——当前不会向任何人主动发送视频分享！");
          effText.innerHTML = `<span>${escapeHtml(zeroMsg)}</span>`;
        } else {
          effBox.classList.remove("is-warn");
          const modeLabel = isAutoMode
            ? `自动发现 · 实际发送给 ${effectiveList.length} 位已授权对象：`
            : `手动指定 · 实际发送给 ${effectiveList.length} 位已授权对象：`;
          const chips = effectiveList.map((t) => {
            const nm = sanitizeReadableTargetName(t);
            const mk = String(t.id_masked || "").trim() || maskIdentifierClient(t.id || t.umo);
            const coreMark = t.is_core === true ? " · CORE" : "";
            return `<span class="chip">${escapeHtml(nm)}（${escapeHtml(mk || "***")}${escapeHtml(coreMark)}）</span>`;
          }).join("");
          const skipTail = !isAutoMode && invalidItems.length > 0
            ? `<span class="muted-text text-xs">（另有 ${invalidItems.length} 位未授权/不在候选已自动跳过）</span>`
            : "";
          effText.innerHTML = `<span>${escapeHtml(modeLabel)}</span>${chips}${skipTail}`;
        }
      }
    }
  }

  function renderFriendPanels() {
    // Companion targets strip (Wizard Step 3)
    const targetsBar = $("companion-targets-bar");
    const targets = state.friends.companion_targets || [];
    if (targets.length > 0) {
      targetsBar.hidden = false;
      const configuredIds = normalizeCompanionTargetIdList(
        state.settingsDirty
          ? state.settingsCompanionTargets
          : getNested(state.config, "companion.target_user_ids", [])
      );
      const modeText = configuredIds.length === 0
        ? "自动发现（仅已授权）"
        : `已手动指定 ${configuredIds.length} 位`;
      const chipsHtml = targets
        .map((t) => {
          const cleanName = sanitizeReadableTargetName(t);
          const hasPrefix = /^(QQ|抖音|B站|哔哩哔哩)\s*[·•\-:：]/.test(cleanName);
          const masked = String(t.id_masked || "").trim() || maskIdentifierClient(t.id || t.umo);
          const chipLabel = hasPrefix ? cleanName : `${labelPlatform(t.platform)} · ${cleanName}`;
          const isAuth = isCompanionTargetAuthorized(t);
          const coreBadge = t.is_core === true
            ? ` <span class="mini-badge is-core">CORE · 核心主人</span>`
            : "";
          const authBadge = isAuth
            ? ` <span class="mini-badge is-running">已授权</span>`
            : ` <span class="mini-badge is-warn">未授权主动联系</span>`;
          return `<span class="chip">${escapeHtml(chipLabel)} <span class="muted-text text-xs">(${escapeHtml(masked || "***")})</span>${coreBadge}${authBadge}</span>`;
        })
        .join("");
      targetsBar.innerHTML = `
        <div class="companion-targets-bar-main">
          <strong>陪伴私聊候选（${escapeHtml(modeText)}）：</strong>${chipsHtml}
        </div>
        <div class="companion-targets-bar-actions">
          <button type="button" class="btn btn-secondary btn-xs" data-goto-companion-targets="1">去勾选分享对象 →</button>
        </div>
      `;
    } else {
      targetsBar.hidden = true;
    }

    // Douyin friends (optional DM channel; Bilibili is QQ-first)
    $("wiz-dy-selected-hint").textContent = state.selectedDyFriend
      ? `已选：${state.selectedDyFriend}`
      : "尚未指定";
    const dyList = $("friends-list-douyin");
    const dyFriends = state.friends.douyin || [];
    if (dyFriends.length === 0) {
      dyList.innerHTML = `<div class="muted-text text-xs">暂无最近私信好友（先扫码登录，或直接在下方输入互关好友昵称、抖音数字 ID 或抖音号）</div>`;
    } else {
      dyList.innerHTML = dyFriends.map((f) => {
        const name = f.nickname || f.id || "好友";
        const selected = state.selectedDyFriend && state.selectedDyFriend === name;
        return `
          <button type="button" class="friend-card ${selected ? "is-selected" : ""}" data-pick-platform="douyin" data-friend-id="${escapeHtml(f.id || name)}" data-friend-name="${escapeHtml(name)}">
            <span class="avatar avatar-sm avatar-douyin" data-avatar-url="${escapeHtml(safeHttpUrl(f.avatar))}" data-avatar-letter="${escapeHtml(name.slice(0, 1))}">${escapeHtml(name.slice(0, 1))}</span>
            <span class="friend-info">
              <span class="friend-name">${escapeHtml(name)}</span>
              ${f.subtitle ? `<span class="friend-sub">${escapeHtml(f.subtitle)}</span>` : ""}
            </span>
            ${selected ? `<span class="provider-check">✓</span>` : ""}
          </button>
        `;
      }).join("");
      hydrateListAvatars(dyList);
    }
  }

  function hydrateListAvatars(rootEl) {
    rootEl.querySelectorAll("[data-avatar-url]").forEach((el) => {
      const url = el.getAttribute("data-avatar-url");
      const letter = el.getAttribute("data-avatar-letter") || "?";
      if (url) renderAvatar(el, url, letter);
    });
  }

  function syncWizardStep3FromConfig() {
    const biliQqMode = getNested(state.config, "proactive.bilibili_qq_share_mode", state.status?.config_summary?.bilibili_qq_share_mode || "smart_video_miniapp_link");
    const qqMode = getNested(state.config, "proactive.qq_share_mode", state.status?.config_summary?.qq_share_mode || "message_only");
    const dyMode = getNested(state.config, "proactive.douyin_share_mode", state.status?.config_summary?.douyin_share_mode || "off");

    $("wiz-mode-bili-qq").value = biliQqMode;
    $("wiz-mode-qq").value = qqMode;
    $("wiz-mode-douyin").value = dyMode;

    const matched = inferWizardMatchedPreset();
    document.querySelectorAll(".preset-card").forEach((card) => {
      const isMatch = Boolean(matched && card.dataset.preset === matched);
      card.classList.toggle("is-selected", isMatch);
      const badge = card.querySelector("[data-preset-badge]");
      if (badge) {
        if (!badge.dataset.defaultLabel) badge.dataset.defaultLabel = badge.textContent;
        badge.textContent = isMatch ? "当前方案" : badge.dataset.defaultLabel;
      }
    });

    renderWizardStep3LiveSummary();
    renderWizardCommentInteractQuick();

    const ciEnabled = Boolean(getNested(state.config, "comment_interact.enabled", state.status?.comment_interact?.enabled || false));
    const bindCount = Array.isArray(state.commentInteract.bindings) ? state.commentInteract.bindings.length : 0;
    const replyModel = resolveCommentDefaultProviderLabel();

    const s3List = $("wiz-step3-consequence-list");
    if (s3List) {
      const lines = [
        `【B 站发到 QQ】当前策略：${labelBiliQqMode(biliQqMode)}（不会启用已退役的 B 站私信）。`,
        `【QQ 通用 / 抖音通道】QQ：${labelShareMode(qqMode)}；抖音私信：${labelShareMode(dyMode)}。`,
        ciEnabled
          ? `【B 站评论区 @ 互动】已开启（已绑定 ${bindCount} 位陪伴熟人，回复使用 ${replyModel}）：有空就看完原视频再自然回复，并自动区分创作者归属。`
          : `【B 站评论区 @ 互动】已关闭（当前已预存 ${bindCount} 位熟人绑定）：绝不会在 B 站公开发任何评论。`,
      ];
      s3List.innerHTML = lines.map((line) => `<li>${escapeHtml(line)}</li>`).join("");
    }
  }

  /* ========================================================================
     10. Render: Watch Result Card & History Wall
     ======================================================================== */

  function renderWatchResultHtml(data) {
    const plat = data.platform === "douyin" ? "douyin" : "bilibili";
    const tagCls = plat === "douyin" ? "tag-douyin" : "tag-bilibili";
    const dur = formatDuration(data.duration_s);
    const modeLabel = labelWatchMode(data.mode_used);
    const confLabel = labelConfidence(data.confidence);
    const elapsed = Number(data.elapsed_s) > 0 ? `${Number(data.elapsed_s).toFixed(1)}s` : "";
    const shareHref = safeHttpUrl(data.share_url);

    const visualList = Array.isArray(data.visual_highlights) ? data.visual_highlights.filter(Boolean) : [];
    const spokenList = Array.isArray(data.spoken_points) ? data.spoken_points.filter(Boolean) : [];
    const comments = Array.isArray(data.notable_comments) ? data.notable_comments.filter(Boolean) : [];
    const timeline = Array.isArray(data.timeline)
      ? data.timeline.filter((entry) => entry && typeof entry === "object" && String(entry.text || "").trim())
      : [];
    const moodText = typeof data.mood_and_bgm === "string"
      ? data.mood_and_bgm.trim()
      : (Array.isArray(data.mood_and_bgm) ? data.mood_and_bgm.filter(Boolean).join(" · ") : "");
    const impression = typeof data.impression === "string" ? data.impression.trim() : "";
    const tasteReason = typeof data.taste_reason === "string" ? data.taste_reason.trim() : "";
    const digestVer = Number(data.digest_version || 1);
    const hasScore = data.self_score !== null && data.self_score !== undefined && Number.isFinite(Number(data.self_score));
    const scoreNum = hasScore ? Number(data.self_score) : 0;
    const audioBadge = resolveAudioStatusBadge(data);
    const tname = String(data.tname || "").trim();
    const isPureAd = Boolean(data.is_pure_ad);

    return `
      <div class="result-card">
        <div class="result-header">
          <div>
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span class="platform-tag ${tagCls}">${escapeHtml(labelPlatform(plat))}</span>
              ${tname ? `<span class="chip">${escapeHtml(tname)}</span>` : ""}
              ${dur ? `<span class="chip tabular duration-badge">时长 ${escapeHtml(dur)}</span>` : ""}
              ${renderPersonaAffinityBadge(data.persona_affinity)}
              ${hasScore ? `<span class="score-pill ${scoreClass(scoreNum)}">自评 ${scoreNum.toFixed(1)} / 10</span>` : ""}
              ${digestVer > 1 ? `<span class="version-badge">v${digestVer}</span>` : ""}
              ${audioBadge ? `<span class="${audioBadge.cls}">${escapeHtml(audioBadge.text)}</span>` : ""}
              ${isPureAd ? `<span class="status-pill pill-warning">疑似纯推广/广告</span>` : ""}
            </div>
            <h4 class="result-title">${escapeHtml(data.title || "已解析的视频作品")}</h4>
            <div class="result-meta">
              ${data.author ? `<span>作者：${escapeHtml(data.author)}</span>` : ""}
              <span>方式：${escapeHtml(modeLabel)}</span>
              ${confLabel ? `<span>${escapeHtml(confLabel)}</span>` : ""}
              ${elapsed ? `<span class="tabular">耗时 ${escapeHtml(elapsed)}</span>` : ""}
            </div>
          </div>
          ${shareHref ? `<button type="button" class="btn btn-secondary btn-xs btn-copy-url" data-copy-url="${escapeHtml(shareHref)}">复制原链接</button>` : ""}
        </div>

        <div class="result-summary-box">
          <strong>看懂总结：</strong>${escapeHtml(data.summary || "已完成画面与内容解析。")}
          ${impression && impression !== String(data.summary || "").trim() ? `<div class="muted-text text-sm" style="margin-top:6px"><strong>主观观感：</strong>${escapeHtml(impression)}</div>` : ""}
          ${tasteReason ? `<div class="muted-text text-sm" style="margin-top:4px"><strong>打分理由：</strong>${escapeHtml(tasteReason)}</div>` : ""}
        </div>

        <div class="result-sections">
          ${timeline.length > 0 ? `
            <div class="result-block">
              <h5>时间线要点</h5>
              <ul class="timeline-list">
                ${timeline.map((item) => `<li><span class="timeline-at">[${escapeHtml(formatTimestampMmSs(item.at))}]</span>${escapeHtml(item.text)}</li>`).join("")}
              </ul>
            </div>
          ` : ""}

          ${visualList.length > 0 ? `
            <div class="result-block">
              <h5>画面亮点</h5>
              <ul class="result-list">
                ${visualList.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}
              </ul>
            </div>
          ` : ""}

          ${spokenList.length > 0 ? `
            <div class="result-block">
              <h5>口播 / 字幕重点</h5>
              <ul class="result-list">
                ${spokenList.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}
              </ul>
            </div>
          ` : ""}

          ${moodText ? `
            <div class="result-block">
              <h5>氛围与配乐</h5>
              <p class="text-sm">${escapeHtml(moodText)}</p>
            </div>
          ` : ""}

          ${comments.length > 0 ? `
            <div class="result-block">
              <h5>热评精选</h5>
              <div class="comment-bubbles">
                ${comments.map((c) => `<div class="comment-bubble">${escapeHtml(c)}</div>`).join("")}
              </div>
            </div>
          ` : ""}
        </div>
      </div>
    `;
  }

  async function fetchProxiedCoverDataUri(rawUrl) {
    const key = String(rawUrl || "").trim();
    if (!key || state.isStandalone) return "";
    if (state.coverProxyCache.has(key)) {
      return state.coverProxyCache.get(key) || "";
    }
    try {
      const data = await apiGet("history/cover-proxy", { url: key }, 12000);
      const safeUri = safeCoverDataUri(data?.data_uri);
      if (state.coverProxyCache.size >= 128) {
        const firstKey = state.coverProxyCache.keys().next().value;
        if (firstKey !== undefined) state.coverProxyCache.delete(firstKey);
      }
      state.coverProxyCache.set(key, safeUri);
      return safeUri;
    } catch (_err) {
      if (state.coverProxyCache.size >= 128) {
        const firstKey = state.coverProxyCache.keys().next().value;
        if (firstKey !== undefined) state.coverProxyCache.delete(firstKey);
      }
      state.coverProxyCache.set(key, "");
      return "";
    }
  }

  function attachCoverImageFallbacks(container) {
    if (!container) return;
    container.querySelectorAll("img.cover-card-img, img.detail-cover-img").forEach((img) => {
      const mediaWrap = img.closest(".cover-card-media, .detail-cover-wrap");
      const isDetail = img.classList.contains("detail-cover-img");

      const finishLoaded = () => {
        img.classList.add("is-loaded");
        if (mediaWrap) {
          mediaWrap.classList.remove("is-loading");
          const skel = mediaWrap.querySelector(".cover-card-skeleton");
          if (skel) skel.remove();
        }
      };

      const renderPlaceholder = () => {
        if (mediaWrap) {
          mediaWrap.classList.remove("is-loading");
          const skel = mediaWrap.querySelector(".cover-card-skeleton");
          if (skel) skel.remove();
          mediaWrap.dataset.coverFallback = "1";
        }
        if (isDetail && mediaWrap) {
          mediaWrap.hidden = true;
          return;
        }
        const plat = img.dataset.platform === "douyin" ? "douyin" : "bilibili";
        const placeholder = document.createElement("div");
        placeholder.className = `cover-card-placeholder ${plat === "douyin" ? "is-douyin" : "is-bilibili"}`;
        placeholder.textContent = labelPlatform(plat);
        img.replaceWith(placeholder);
      };

      const handleFailure = async () => {
        const origUrl = String(img.dataset.coverSrc || "").trim();
        if (!origUrl || img.dataset.proxyTried === "1" || state.isStandalone) {
          renderPlaceholder();
          return;
        }
        img.dataset.proxyTried = "1";
        const dataUri = await fetchProxiedCoverDataUri(origUrl);
        if (!img.isConnected) return;
        if (!dataUri) {
          renderPlaceholder();
          return;
        }
        img.addEventListener("load", () => {
          if (img.naturalWidth > 0) finishLoaded();
          else renderPlaceholder();
        }, { once: true });
        img.addEventListener("error", renderPlaceholder, { once: true });
        img.src = dataUri;
      };

      if (img.complete) {
        if (img.naturalWidth > 0) {
          finishLoaded();
          return;
        }
        handleFailure();
        return;
      }

      img.addEventListener("load", () => {
        if (img.naturalWidth > 0) finishLoaded();
        else handleFailure();
      }, { once: true });
      img.addEventListener("error", () => {
        handleFailure();
      }, { once: true });
    });
  }

  async function handleRetryHistory(mediaKey, triggerBtn) {
    const mk = String(mediaKey || "").trim();
    if (!mk || state.retryingKeys.has(mk)) return;
    state.retryingKeys.add(mk);
    const origText = triggerBtn ? triggerBtn.textContent : "重试";
    const startedAt = Date.now();
    let tickTimer = null;
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = "重试中 0.0s";
      tickTimer = window.setInterval(() => {
        const sec = ((Date.now() - startedAt) / 1000).toFixed(1);
        triggerBtn.textContent = `重试中 ${sec}s`;
      }, 200);
    }
    try {
      const res = await apiPost("history/retry", { media_key: mk }, 90000);
      const elapsed = Number(res?.elapsed_s || ((Date.now() - startedAt) / 1000)).toFixed(1);
      if (res?.item && typeof res.item === "object") {
        const idx = state.history.findIndex((h) => h.media_key === mk);
        if (idx >= 0) state.history[idx] = res.item;
        renderHistory();
      } else {
        await loadHistory(true);
      }
      showToast(`重试成功（用时 ${elapsed}s）`, "success");
      const detailModal = $("history-detail-modal");
      if (detailModal && !detailModal.hidden && detailModal.dataset.mediaKey === mk) {
        openHistoryDetailModal(mk);
      }
    } catch (err) {
      showToast(err.message || "重试观看失败", "error");
    } finally {
      if (tickTimer) window.clearInterval(tickTimer);
      state.retryingKeys.delete(mk);
      if (triggerBtn && triggerBtn.isConnected) {
        triggerBtn.disabled = false;
        triggerBtn.textContent = origText;
      }
    }
  }

  function openHistoryDetailModal(mediaKey) {
    const mk = String(mediaKey || "").trim();
    const modal = $("history-detail-modal");
    const titleEl = $("history-detail-title");
    const bodyEl = $("history-detail-body");
    const footerEl = $("history-detail-footer");
    if (!modal || !bodyEl || !footerEl) return;

    const item = state.history.find((h) => String(h.media_key || "") === mk);
    if (!item) {
      showToast("未找到该条视频详情", "warning");
      return;
    }

    const plat = item.platform === "douyin" ? "douyin" : "bilibili";
    const tagCls = plat === "douyin" ? "tag-douyin" : "tag-bilibili";
    const stBadge = labelHistoryState(item.state, item.comment_verification_status, item.comment_verification_sole_share);
    const affBadge = renderPersonaAffinityBadge(item.persona_affinity);
    const hasScore = item.self_score !== null && item.self_score !== undefined && Number.isFinite(Number(item.self_score));
    const scoreNum = hasScore ? Number(item.self_score) : 0;
    const coverUrl = normalizeCoverUrl(item.cover_url);
    const href = safeHttpUrl(item.share_url);
    const durText = formatDuration(item.duration_s);
    const sourceLabel = labelSourceChannel(item.source_channel);
    const authorName = item.author || item.author_name || "";
    const highlights = Array.isArray(item.visual_highlights) ? item.visual_highlights.filter(Boolean) : [];
    const spoken = Array.isArray(item.spoken_points) ? item.spoken_points.filter(Boolean) : [];
    const timeline = Array.isArray(item.timeline) ? item.timeline.filter(Boolean) : [];
    const lastErr = String(item.last_error || "").trim();

    if (titleEl) titleEl.textContent = item.title || "视频观看详情";
    modal.dataset.mediaKey = mk;

    bodyEl.innerHTML = `
      ${coverUrl ? `<div class="detail-cover-wrap is-loading"><div class="cover-card-skeleton" aria-hidden="true"></div><img class="detail-cover-img" src="${escapeHtml(coverUrl)}" data-cover-src="${escapeHtml(coverUrl)}" data-platform="${plat}" alt="${escapeHtml(item.title || "视频封面")}" referrerpolicy="no-referrer" loading="lazy"></div>` : ""}
      <div class="detail-meta-strip">
        <span class="platform-tag ${tagCls}">${escapeHtml(labelPlatform(plat))}</span>
        <span class="status-pill ${stBadge.cls}">${escapeHtml(stBadge.text)}</span>
        ${affBadge}
        ${hasScore ? `<span class="score-pill ${scoreClass(scoreNum)}">${scoreNum.toFixed(1)} 分</span>` : ""}
        ${item.tname ? `<span class="chip">${escapeHtml(item.tname)}</span>` : ""}
        ${sourceLabel ? `<span class="chip">${escapeHtml(sourceLabel)}</span>` : ""}
        ${durText ? `<span class="chip tabular">${escapeHtml(durText)}</span>` : ""}
        ${authorName ? `<span class="muted-text text-xs">UP：${escapeHtml(authorName)}</span>` : ""}
      </div>
      ${lastErr ? `<div class="cover-card-error">最近失败原因：${escapeHtml(lastErr)}</div>` : ""}
      <div class="detail-section">
        <h4>视频摘要</h4>
        <p class="text-sm">${escapeHtml(item.summary || "暂无摘要（可点击下方「一键重试」重新理解）")}</p>
      </div>
      ${item.impression ? `<div class="detail-section"><h4>观看观感</h4><p class="text-sm">${escapeHtml(item.impression)}</p></div>` : ""}
      ${item.taste_reason ? `<div class="detail-section"><h4>人格偏好理由</h4><p class="text-sm">${escapeHtml(item.taste_reason)}</p></div>` : ""}
      ${highlights.length > 0 ? `<div class="detail-section"><h4>画面亮点</h4><ul class="detail-list">${highlights.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul></div>` : ""}
      ${spoken.length > 0 ? `<div class="detail-section"><h4>口播与字幕要点</h4><ul class="detail-list">${spoken.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul></div>` : ""}
      ${timeline.length > 0 ? `<div class="detail-section"><h4>关键时间轴</h4><ul class="detail-list">${timeline.map((t) => {
        const at = t && typeof t === "object" ? formatTimestampMmSs(t.at) : "";
        const txt = t && typeof t === "object" ? String(t.text || "") : String(t || "");
        return `<li>${at ? `<strong class="tabular">${escapeHtml(at)}</strong> ` : ""}${escapeHtml(txt)}</li>`;
      }).join("")}</ul></div>` : ""}
    `;

    footerEl.innerHTML = `
      <button type="button" class="btn btn-secondary btn-sm" data-modal-retry-key="${escapeHtml(mk)}">${item.state === "failed" ? "一键重试" : "重新理解"}</button>
      ${href ? `<button type="button" class="btn btn-ghost btn-sm btn-copy-url" data-copy-url="${escapeHtml(href)}">复制原链接</button>` : ""}
      <button type="button" class="btn btn-primary btn-sm" data-modal-close-detail="1">关闭</button>
    `;

    modal.hidden = false;
    attachCoverImageFallbacks(bodyEl);
  }

  function closeHistoryDetailModal() {
    const modal = $("history-detail-modal");
    if (modal) {
      modal.hidden = true;
      delete modal.dataset.mediaKey;
    }
  }

  function renderHistory() {
    const container = $("history-list");
    if (!container) return;

    const isWall = state.historyView !== "list";
    container.classList.toggle("history-wall-grid", isWall);
    container.classList.toggle("history-grid", !isWall);

    const q = state.historyQuery.trim().toLowerCase();
    const filtered = state.historySearchActive
      ? state.history
      : state.history.filter((item) => {
        if (!q) return true;
        const hay = `${item.title || ""} ${item.author || item.author_name || ""} ${item.summary || ""} ${item.taste_reason || ""}`.toLowerCase();
        return hay.includes(q);
      });

    if (filtered.length === 0) {
      container.innerHTML = `<div class="empty-state">${q ? "没有找到匹配的视频记录，换个关键词或点「检索记忆」试试吧" : "当前筛选条件下暂无观看记录"}</div>`;
      return;
    }

    if (isWall) {
      container.innerHTML = filtered.map((item) => {
        const plat = item.platform === "douyin" ? "douyin" : "bilibili";
        const tagCls = plat === "douyin" ? "tag-douyin" : "tag-bilibili";
        const stBadge = labelHistoryState(item.state, item.comment_verification_status, item.comment_verification_sole_share);
        const isFailed = String(item.state || "").toLowerCase() === "failed";
        const href = safeHttpUrl(item.share_url);
        const coverUrl = normalizeCoverUrl(item.cover_url);
        const timeText = formatRelativeTime(item.updated_at);
        const durText = formatDuration(item.duration_s);
        const isPinned = Boolean(item.pinned);
        const hasScore = item.self_score !== null && item.self_score !== undefined && Number.isFinite(Number(item.self_score));
        const scoreNum = hasScore ? Number(item.self_score) : 0;
        const affBadge = renderPersonaAffinityBadge(item.persona_affinity);
        const sourceLabel = labelSourceChannel(item.source_channel);
        const authorName = item.author || item.author_name || "";
        const mediaKey = String(item.media_key || "").trim();
        const lastErr = String(item.last_error || "").trim();
        const isRetrying = state.retryingKeys.has(mediaKey);

        const mediaHtml = coverUrl
          ? `<div class="cover-card-skeleton" aria-hidden="true"></div><img class="cover-card-img" src="${escapeHtml(coverUrl)}" data-cover-src="${escapeHtml(coverUrl)}" alt="${escapeHtml(item.title || "视频封面")}" data-platform="${plat}" referrerpolicy="no-referrer" loading="lazy">`
          : `<div class="cover-card-placeholder ${plat === "douyin" ? "is-douyin" : "is-bilibili"}">${escapeHtml(labelPlatform(plat))}</div>`;

        return `
          <article class="cover-card ${isPinned ? "is-pinned" : ""} ${isFailed ? "is-failed" : ""}">
            <div class="cover-card-media ${coverUrl ? "is-loading" : ""}" data-detail-key="${escapeHtml(mediaKey)}" role="button" tabindex="0" aria-label="查看详情">
              ${mediaHtml}
              <div class="cover-card-overlay-top">
                <div class="cover-card-overlay-top-left">
                  <span class="platform-tag ${tagCls}">${escapeHtml(labelPlatform(plat))}</span>
                  ${isPinned ? `<span class="pin-badge">置顶</span>` : ""}
                  ${sourceLabel ? `<span class="chip">${escapeHtml(sourceLabel)}</span>` : ""}
                </div>
                <span class="status-pill ${stBadge.cls}">${escapeHtml(stBadge.text)}</span>
              </div>
              <div class="cover-card-overlay-bottom">
                <div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap">
                  ${affBadge}
                  ${hasScore ? `<span class="score-pill ${scoreClass(scoreNum)}">${scoreNum.toFixed(1)}</span>` : ""}
                </div>
                ${durText ? `<span class="cover-card-duration tabular">${escapeHtml(durText)}</span>` : ""}
              </div>
            </div>
            <div class="cover-card-body">
              <div class="cover-card-title">${escapeHtml(item.title || "未命名作品")}</div>
              <div class="cover-card-meta">
                <span>${authorName ? escapeHtml(authorName) : escapeHtml(labelWatchMode(item.mode_used))}</span>
                ${item.tname ? `<span>· ${escapeHtml(item.tname)}</span>` : ""}
                <span>· ${escapeHtml(timeText)}</span>
              </div>
              ${isFailed && lastErr
                ? `<div class="cover-card-error">${escapeHtml(lastErr)}</div>`
                : `<p class="cover-card-summary">${escapeHtml(item.summary || item.taste_reason || "暂无摘要")}</p>`}
              <div class="cover-card-foot">
                <span class="history-item-actions">
                  ${mediaKey ? `<button type="button" class="btn btn-ghost btn-xs" data-detail-key="${escapeHtml(mediaKey)}">详情</button>` : ""}
                  ${mediaKey ? `<button type="button" class="btn ${isFailed ? "btn-primary" : "btn-ghost"} btn-xs" data-retry-key="${escapeHtml(mediaKey)}" ${isRetrying ? "disabled" : ""}>${isFailed ? "一键重试" : "重刷"}</button>` : ""}
                  ${mediaKey ? `<button type="button" class="btn btn-ghost btn-xs btn-pin ${isPinned ? "is-pinned" : ""}" data-pin-key="${escapeHtml(mediaKey)}" data-pin-next="${isPinned ? "false" : "true"}">${isPinned ? "取消置顶" : "置顶"}</button>` : ""}
                </span>
                ${href ? `<button type="button" class="btn btn-ghost btn-xs btn-copy-url" data-copy-url="${escapeHtml(href)}">复制原链接</button>` : ""}
              </div>
            </div>
          </article>
        `;
      }).join("");
      attachCoverImageFallbacks(container);
      return;
    }

    container.innerHTML = filtered.map((item) => {
      const plat = item.platform === "douyin" ? "douyin" : "bilibili";
      const tagCls = plat === "douyin" ? "tag-douyin" : "tag-bilibili";
      const stBadge = labelHistoryState(item.state, item.comment_verification_status, item.comment_verification_sole_share);
      const isFailed = String(item.state || "").toLowerCase() === "failed";
      const href = safeHttpUrl(item.share_url);
      const dur = formatDuration(item.duration_s);
      const timeText = formatRelativeTime(item.updated_at);
      const isPinned = Boolean(item.pinned);
      const digestVer = Number(item.digest_version || 1);
      const hasScore = item.self_score !== null && item.self_score !== undefined && Number.isFinite(Number(item.self_score));
      const scoreNum = hasScore ? Number(item.self_score) : 0;
      const affBadge = renderPersonaAffinityBadge(item.persona_affinity);
      const sourceLabel = labelSourceChannel(item.source_channel);
      const authorName = item.author || item.author_name || "";
      const tasteReason = String(item.taste_reason || "").trim();
      const mediaKey = String(item.media_key || "").trim();
      const isRetrying = state.retryingKeys.has(mediaKey);

      return `
        <article class="history-item ${isPinned ? "is-pinned" : ""}">
          <div class="history-item-top">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span class="platform-tag ${tagCls}">${escapeHtml(labelPlatform(plat))}</span>
              ${dur ? `<span class="chip tabular duration-badge">时长 ${escapeHtml(dur)}</span>` : ""}
              ${isPinned ? `<span class="pin-badge">置顶</span>` : ""}
              ${affBadge}
              ${sourceLabel ? `<span class="chip">${escapeHtml(sourceLabel)}</span>` : ""}
              ${hasScore ? `<span class="score-pill ${scoreClass(scoreNum)}">${scoreNum.toFixed(1)} 分</span>` : ""}
              ${digestVer > 1 ? `<span class="version-badge">v${digestVer}</span>` : ""}
            </div>
            <span class="status-pill ${stBadge.cls}">${escapeHtml(stBadge.text)}</span>
          </div>
          <div class="history-item-title">${escapeHtml(item.title || "未命名作品")}</div>
          <div class="muted-text text-xs">
            ${authorName ? `作者：${escapeHtml(authorName)} · ` : ""}${escapeHtml(labelWatchMode(item.mode_used))}
          </div>
          <p class="history-item-summary">${escapeHtml(item.summary || "暂无摘要")}</p>
          ${tasteReason ? `<div class="history-taste-reason">喜欢理由：${escapeHtml(tasteReason)}</div>` : ""}
          <div class="history-item-foot">
            <span>${escapeHtml(timeText)}</span>
            <span class="history-item-actions">
              ${mediaKey ? `<button type="button" class="btn btn-ghost btn-xs" data-detail-key="${escapeHtml(mediaKey)}">详情</button>` : ""}
              ${mediaKey ? `<button type="button" class="btn ${isFailed ? "btn-primary" : "btn-ghost"} btn-xs" data-retry-key="${escapeHtml(mediaKey)}" ${isRetrying ? "disabled" : ""}>${isFailed ? "一键重试" : "重刷"}</button>` : ""}
              ${mediaKey ? `<button type="button" class="btn btn-ghost btn-xs btn-pin ${isPinned ? "is-pinned" : ""}" data-pin-key="${escapeHtml(mediaKey)}" data-pin-next="${isPinned ? "false" : "true"}">${isPinned ? "取消置顶" : "置顶"}</button>` : ""}
              ${href ? `<button type="button" class="btn btn-ghost btn-xs" data-rewatch-url="${escapeHtml(href)}">再次试看</button>` : ""}
              ${href ? `<button type="button" class="btn btn-ghost btn-xs btn-copy-url" data-copy-url="${escapeHtml(href)}">复制原链接</button>` : ""}
            </span>
          </div>
        </article>
      `;
    }).join("");
  }

  /* ========================================================================
     11. Render & Save: Settings Form
     ======================================================================== */

  const SETTINGS_PAGE_LABELS = {
    models: "模型配置",
    "general-basic": "通用配置",
    "general-advanced": "高级通用",
    "bili-basic": "B 站配置",
    "bili-advanced": "高级 B 站",
    "douyin-basic": "抖音配置",
    "douyin-advanced": "高级抖音",
  };

  function syncSettingsToggleRows() {
    const form = $("settings-form");
    if (!form) return;
    form.querySelectorAll(".toggle-row").forEach((row) => {
      const cb = row.querySelector('input[type="checkbox"]');
      const sw = row.querySelector(".switch");
      if (!cb || !sw) return;
      let wrap = sw.parentElement;
      if (!wrap || !wrap.classList.contains("toggle-control-wrap")) {
        wrap = document.createElement("span");
        wrap.className = "toggle-control-wrap";
        const pill = document.createElement("span");
        pill.className = "toggle-state-pill";
        sw.parentNode.insertBefore(wrap, sw);
        wrap.appendChild(pill);
        wrap.appendChild(sw);
      }
      const pill = wrap.querySelector(".toggle-state-pill");
      const isOn = Boolean(cb.checked);
      row.classList.toggle("is-on", isOn);
      if (pill) pill.textContent = isOn ? "已开启" : "已关闭";
    });
  }

  function updateSettingsSubtabDirtyBadges(perPageCounts) {
    const subnav = $("settings-subnav");
    if (!subnav) return;
    subnav.querySelectorAll("[data-settings-page]").forEach((btn) => {
      const pid = btn.dataset.settingsPage || "";
      const cnt = Number((perPageCounts && perPageCounts[pid]) || 0);
      btn.classList.toggle("is-dirty", cnt > 0);
      let badge = btn.querySelector(".subtab-dirty-badge");
      if (cnt > 0) {
        if (!badge) {
          badge = document.createElement("span");
          badge.className = "subtab-dirty-badge";
          btn.appendChild(badge);
        }
        badge.textContent = String(cnt);
      } else if (badge) {
        badge.remove();
      }
    });
  }

  function computeSettingsDiff() {
    const form = $("settings-form");
    const snap = state.configSnapshot;
    const perPage = {};
    let total = 0;
    if (!form || !snap) return { total: 0, perPage };

    const mark = (pageId) => {
      total += 1;
      if (pageId) perPage[pageId] = (perPage[pageId] || 0) + 1;
    };

    const normList = (arr) => (Array.isArray(arr) ? arr.map((x) => String(x || "").trim()).filter(Boolean) : []);

    form.querySelectorAll("[data-cfg]").forEach((el) => {
      const path = el.dataset.cfg;
      const snapVal = getNested(snap, path, undefined);
      const pageId = el.closest("[data-settings-pane]")?.dataset.settingsPane || "";
      let changed = false;
      if (el.type === "checkbox") {
        changed = Boolean(el.checked) !== Boolean(snapVal);
      } else if (el.dataset.type === "int") {
        const cur = parseInt(el.value, 10);
        const orig = parseInt(snapVal, 10);
        changed = Number.isFinite(cur) && Number.isFinite(orig)
          ? cur !== orig
          : String(el.value || "").trim() !== String(snapVal ?? "").trim();
      } else if (el.dataset.type === "float") {
        const cur = parseFloat(el.value);
        const orig = parseFloat(snapVal);
        changed = Number.isFinite(cur) && Number.isFinite(orig)
          ? Math.abs(cur - orig) > 1e-6
          : String(el.value || "").trim() !== String(snapVal ?? "").trim();
      } else if (el.dataset.type === "list") {
        changed = parseListText(el.value).join("\n") !== normList(snapVal).join("\n");
      } else {
        changed = String(el.value || "").trim() !== String(snapVal ?? "").trim();
      }
      if (changed) mark(pageId);
    });

    // 1. proactive.browse_platforms (general-basic)
    const curPlats = [];
    if ($("cfg-browse-bilibili")?.checked) curPlats.push("bilibili");
    if ($("cfg-browse-douyin")?.checked) curPlats.push("douyin");
    const effCurPlats = (curPlats.length > 0 ? curPlats : ["bilibili", "douyin"]).slice().sort().join(",");
    const snapPlats = normList(getNested(snap, "proactive.browse_platforms", ["douyin", "bilibili"]));
    const effSnapPlats = (snapPlats.length > 0 ? snapPlats : ["bilibili", "douyin"]).slice().sort().join(",");
    if (effCurPlats !== effSnapPlats) mark("general-basic");

    // 2. proactive.bili_zone_names (bili-basic)
    const curZones = [];
    const seenCurZ = new Set();
    const zoneChipsWrap = $("bili-zone-chips");
    if (zoneChipsWrap) {
      zoneChipsWrap.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
        if (cb.checked && !seenCurZ.has(cb.value)) {
          seenCurZ.add(cb.value);
          curZones.push(cb.value);
        }
      });
    }
    const customZonesInput = $("cfg-bili-zones-custom");
    if (customZonesInput) {
      for (const z of parseListText(customZonesInput.value)) {
        if (!seenCurZ.has(z)) {
          seenCurZ.add(z);
          curZones.push(z);
        }
      }
    }
    const snapZones = [...new Set(normList(getNested(snap, "proactive.bili_zone_names", [])))];
    if (curZones.slice().sort().join("\n") !== snapZones.slice().sort().join("\n")) {
      mark("bili-basic");
    }

    // 3. understanding.fallback_provider_ids (models)
    const curFb = Array.isArray(state.settingsFallbackProviders) ? state.settingsFallbackProviders : [];
    const snapFb = normList(getNested(snap, "understanding.fallback_provider_ids", []));
    if (curFb.join("\n") !== snapFb.join("\n")) mark("models");

    // 4. comment_interact.reply_provider_id (models)
    const biliReplySel = $("cfg-bili-reply-provider");
    if (biliReplySel) {
      const curReply = String(biliReplySel.value || "").trim();
      const snapReply = String(getNested(snap, "comment_interact.reply_provider_id", "") || "").trim();
      if (curReply !== snapReply) mark("models");
    }

    // 5. companion.target_user_ids (general-basic)
    const curCompanionIds = normalizeCompanionTargetIdList(state.settingsCompanionTargets);
    const snapCompanionIds = normalizeCompanionTargetIdList(getNested(snap, "companion.target_user_ids", []));
    if (curCompanionIds.join("\n") !== snapCompanionIds.join("\n")) {
      mark("general-basic");
    }

    // 6. decision.enabled_scenes (models)
    const curDecScenes = normalizeDecisionScenes(state.settingsDecisionScenes);
    const snapDecScenes = normalizeDecisionScenes(getNested(snap, "decision.enabled_scenes", ALL_DECISION_SCENES));
    if (curDecScenes.join("\n") !== snapDecScenes.join("\n")) {
      mark("models");
    }

    return { total, perPage };
  }

  function applySettingsDirtyUI(totalCount, perPageCounts) {
    const dirty = totalCount > 0;
    state.settingsDirty = dirty;
    $("settings-dirty-dot").hidden = !dirty;
    $("settings-dirty-text").textContent = dirty
      ? `有 ${totalCount} 项未保存改动（Ctrl+S 快速保存）`
      : "所有设置已与插件同步";
    $("btn-settings-reset").disabled = !dirty;
    updateSettingsSubtabDirtyBadges(perPageCounts || {});
  }

  function recomputeSettingsDirty() {
    if (!state.configSnapshot) {
      applySettingsDirtyUI(1, {});
      return;
    }
    const { total, perPage } = computeSettingsDiff();
    applySettingsDirtyUI(total, perPage);
  }

  function setSettingsDirty(dirty) {
    if (!dirty) {
      applySettingsDirtyUI(0, {});
      return;
    }
    recomputeSettingsDirty();
  }

  function clearSettingsSearch(restoreActivePage = true) {
    const input = $("settings-search");
    if (input && input.value) input.value = "";
    const form = $("settings-form");
    if (form) {
      form.classList.remove("is-searching");
      form.querySelectorAll(".is-search-visible").forEach((el) => el.classList.remove("is-search-visible"));
      form.querySelectorAll(".is-search-hidden").forEach((el) => el.classList.remove("is-search-hidden"));
      form.querySelectorAll(".search-pane-badge").forEach((el) => el.remove());
    }
    const statusEl = $("settings-search-status");
    const clearBtn = $("btn-settings-search-clear");
    const emptyEl = $("settings-search-empty");
    if (statusEl) statusEl.hidden = true;
    if (clearBtn) clearBtn.hidden = true;
    if (emptyEl) emptyEl.hidden = true;
    if (restoreActivePage) switchSettingsPage(state.activeSettingsPage);
  }

  function applySettingsSearch(rawQuery) {
    const q = String(rawQuery || "").trim().toLowerCase();
    const tokens = q.split(/\s+/).filter(Boolean);
    const form = $("settings-form");
    const statusEl = $("settings-search-status");
    const clearBtn = $("btn-settings-search-clear");
    const emptyEl = $("settings-search-empty");
    if (!form) return;

    if (tokens.length === 0) {
      clearSettingsSearch(true);
      return;
    }

    form.classList.add("is-searching");
    if (clearBtn) clearBtn.hidden = false;

    const matchesTokens = (text) => {
      const hay = String(text || "").toLowerCase();
      return tokens.every((tok) => hay.includes(tok));
    };

    let matchedItems = 0;
    const matchedPages = new Set();

    form.querySelectorAll("[data-settings-pane]").forEach((pane) => {
      const pageId = pane.dataset.settingsPane || "";
      const pageLabel = SETTINGS_PAGE_LABELS[pageId] || pageId;
      let paneHasMatch = false;

      pane.querySelectorAll(":scope > .card").forEach((card) => {
        card.querySelectorAll(".search-pane-badge").forEach((b) => b.remove());
        const headEl = card.querySelector(".panel-heading");
        const headText = `${pageLabel} ${headEl ? headEl.textContent : ""}`;
        const headMatched = matchesTokens(headText);

        if (card.classList.contains("settings-shortcut-card")) {
          const hit = matchesTokens(`${pageLabel} ${card.textContent}`);
          card.classList.toggle("is-search-hidden", !hit);
          if (hit) {
            paneHasMatch = true;
            matchedItems += 1;
            matchedPages.add(pageId);
          }
          return;
        }

        const itemSelector = ".toggle-row, .field, .browse-platforms-row, .settings-info-item";
        const items = Array.from(card.querySelectorAll(itemSelector)).filter(
          (el) => !el.parentElement?.closest(itemSelector)
        );
        let cardMatches = 0;
        items.forEach((item) => {
          const hit = headMatched || matchesTokens(`${pageLabel} ${headEl ? headEl.textContent : ""} ${item.textContent}`);
          item.classList.toggle("is-search-hidden", !hit);
          if (hit) cardMatches += 1;
        });

        card.querySelectorAll(".settings-fields-row, .settings-grid, .settings-info-list, .dm-config-box, .media-cap-guide").forEach((grp) => {
          const kids = Array.from(grp.querySelectorAll(itemSelector)).filter(
            (el) => !el.parentElement?.closest(itemSelector)
          );
          if (kids.length > 0) {
            const anyVis = kids.some((k) => !k.classList.contains("is-search-hidden"));
            grp.classList.toggle("is-search-hidden", !anyVis);
          }
        });

        const cardHit = cardMatches > 0;
        card.classList.toggle("is-search-hidden", !cardHit);
        if (cardHit) {
          paneHasMatch = true;
          matchedItems += cardMatches;
          matchedPages.add(pageId);
          if (headEl) {
            const badge = document.createElement("button");
            badge.type = "button";
            badge.className = "search-pane-badge";
            badge.dataset.jumpSettingsPage = pageId;
            badge.textContent = `来自：${pageLabel} · 进入该页 →`;
            headEl.appendChild(badge);
          }
        }
      });

      pane.classList.toggle("is-search-visible", paneHasMatch);
    });

    if (statusEl) {
      statusEl.hidden = false;
      statusEl.textContent = matchedItems > 0
        ? `找到 ${matchedItems} 项设置（跨 ${matchedPages.size} 个分页）`
        : "未找到匹配设置";
    }
    if (emptyEl) emptyEl.hidden = matchedItems > 0;
  }

  function populateSettingsForm(cfg) {
    if (!cfg) return;
    const form = $("settings-form");
    if (!form) return;

    populateJudgeProviderSelects(true);
    populateVisionProviderSelect(true);
    populateLongVideoProviderSelect(true);
    populateSttProviderSelect(true);
    populateEmbeddingProviderSelect(true);
    populateDecisionProviderSelect(true);
    populateSmartLlmSlotSelects(true);
    populateFallbackProviderPicker(true);

    form.querySelectorAll("[data-cfg]").forEach((el) => {
      const path = el.dataset.cfg;
      const val = getNested(cfg, path, undefined);
      if (el.type === "checkbox") {
        el.checked = Boolean(val);
      } else if (el.dataset.type === "list") {
        el.value = Array.isArray(val) ? val.join(", ") : String(val || "");
      } else if (val !== undefined && val !== null) {
        el.value = String(val);
      } else {
        el.value = "";
      }
    });

    const browsePlatforms = getNested(cfg, "proactive.browse_platforms", ["douyin", "bilibili"]);
    const platSet = new Set(Array.isArray(browsePlatforms) ? browsePlatforms : []);
    $("cfg-browse-douyin").checked = platSet.has("douyin");
    $("cfg-browse-bilibili").checked = platSet.has("bilibili");

    applyBiliZoneNamesToForm(getNested(cfg, "proactive.bili_zone_names", []));

    state.settingsCompanionTargets = normalizeCompanionTargetIdList(
      getNested(cfg, "companion.target_user_ids", [])
    );
    renderCompanionTargetsPicker();

    state.settingsDecisionScenes = normalizeDecisionScenes(
      getNested(cfg, "decision.enabled_scenes", ALL_DECISION_SCENES)
    );
    updateDecisionAvailabilityAndCrossSlotHints(
      String(getNested(cfg, "decision.provider_id", "") || "").trim()
    );

    syncSettingsToggleRows();
    setSettingsDirty(false);
  }

  function collectSettingsPayload() {
    const form = $("settings-form");
    const payload = {};

    form.querySelectorAll("[data-cfg]").forEach((el) => {
      const path = el.dataset.cfg;
      let value;
      if (el.type === "checkbox") {
        value = el.checked;
      } else if (el.dataset.type === "int") {
        const parsed = parseInt(el.value, 10);
        if (!Number.isFinite(parsed)) return;
        value = parsed;
      } else if (el.dataset.type === "float") {
        const parsed = parseFloat(el.value);
        if (!Number.isFinite(parsed)) return;
        value = parsed;
      } else if (el.dataset.type === "list") {
        value = parseListText(el.value);
      } else {
        value = el.value.trim();
      }
      setNested(payload, path, value);
    });

    const browsePlatforms = [];
    if ($("cfg-browse-douyin").checked) browsePlatforms.push("douyin");
    if ($("cfg-browse-bilibili").checked) browsePlatforms.push("bilibili");
    setNested(payload, "proactive.browse_platforms", browsePlatforms.length > 0 ? browsePlatforms : ["douyin", "bilibili"]);

    const selectedZones = [];
    const seenZones = new Set();
    const zoneChipsWrap = $("bili-zone-chips");
    if (zoneChipsWrap) {
      zoneChipsWrap.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
        if (cb.checked && !seenZones.has(cb.value)) {
          seenZones.add(cb.value);
          selectedZones.push(cb.value);
        }
      });
    }
    const customZonesInput = $("cfg-bili-zones-custom");
    if (customZonesInput) {
      for (const z of parseListText(customZonesInput.value)) {
        if (!seenZones.has(z)) {
          seenZones.add(z);
          selectedZones.push(z);
        }
      }
    }
    setNested(payload, "proactive.bili_zone_names", selectedZones);
    setNested(
      payload,
      "understanding.fallback_provider_ids",
      Array.isArray(state.settingsFallbackProviders) ? [...state.settingsFallbackProviders] : []
    );
    const biliReplySel = $("cfg-bili-reply-provider");
    if (biliReplySel) {
      setNested(payload, "comment_interact.reply_provider_id", String(biliReplySel.value || "").trim());
    }
    setNested(
      payload,
      "companion.target_user_ids",
      normalizeCompanionTargetIdList(state.settingsCompanionTargets)
    );
    setNested(
      payload,
      "decision.enabled_scenes",
      normalizeDecisionScenes(state.settingsDecisionScenes)
    );

    return payload;
  }

  const _UNORDERED_SETTINGS_LIST_PATHS = new Set([
    "proactive.browse_platforms",
    "proactive.bili_zone_names",
  ]);

  function settingsValuesEqual(path, leftVal, rightVal) {
    if (Array.isArray(leftVal) || Array.isArray(rightVal)) {
      const norm = (arr) => (Array.isArray(arr) ? arr.map((x) => String(x ?? "").trim()).filter(Boolean) : []);
      let a = norm(leftVal);
      let b = norm(rightVal);
      if (_UNORDERED_SETTINGS_LIST_PATHS.has(path)) {
        a = [...new Set(a)].sort();
        b = [...new Set(b)].sort();
      }
      if (a.length !== b.length) return false;
      for (let i = 0; i < a.length; i += 1) {
        if (a[i] !== b[i]) return false;
      }
      return true;
    }
    if (typeof leftVal === "boolean" || typeof rightVal === "boolean") {
      return Boolean(leftVal) === Boolean(rightVal);
    }
    if (typeof leftVal === "number" || typeof rightVal === "number") {
      const a = Number(leftVal);
      const b = Number(rightVal);
      if (Number.isFinite(a) && Number.isFinite(b)) {
        return Math.abs(a - b) <= 1e-6;
      }
    }
    return String(leftVal ?? "").trim() === String(rightVal ?? "").trim();
  }

  function collectChangedSettingsPatch(fullPayload, snapshot) {
    if (!snapshot || typeof snapshot !== "object") {
      return deepClone(fullPayload || {});
    }
    const diff = {};
    for (const [sec, fields] of Object.entries(fullPayload || {})) {
      if (!fields || typeof fields !== "object") continue;
      for (const [key, val] of Object.entries(fields)) {
        const path = `${sec}.${key}`;
        const snapVal = getNested(snapshot, path, undefined);
        if (!settingsValuesEqual(path, val, snapVal)) {
          if (!diff[sec]) diff[sec] = {};
          diff[sec][key] = deepClone(val);
        }
      }
    }
    return diff;
  }

  function applyBiliZoneNamesToForm(zoneNames) {
    const rawList = Array.isArray(zoneNames)
      ? zoneNames.map((z) => String(z || "").trim()).filter(Boolean)
      : parseListText(String(zoneNames || ""));
    const zoneList = [...new Set(rawList)];
    const zoneSet = new Set(zoneList);
    const presetZoneVals = new Set();
    const zoneChipsWrap = $("bili-zone-chips");
    if (zoneChipsWrap) {
      zoneChipsWrap.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
        presetZoneVals.add(cb.value);
        cb.checked = zoneSet.has(cb.value);
      });
    }
    const customZonesInput = $("cfg-bili-zones-custom");
    if (customZonesInput) {
      const extraZones = zoneList.filter((z) => !presetZoneVals.has(z));
      customZonesInput.value = extraZones.join(", ");
    }
  }

  function syncTab05ControlFromConfig(path, value) {
    const form = $("settings-form");
    if (!form) return;
    const el = form.querySelector(`[data-cfg="${path}"]`);
    if (el) {
      if (el.type === "checkbox") {
        el.checked = Boolean(value);
      } else if (el.dataset.type === "list") {
        el.value = Array.isArray(value) ? value.join("\n") : String(value ?? "");
      } else {
        el.value = value ?? "";
      }
      if (path === "decision.provider_id") {
        updateDecisionAvailabilityAndCrossSlotHints(String(value || "").trim());
      }
      syncSettingsToggleRows();
      return;
    }
    if (path === "comment_interact.reply_provider_id") {
      const sel = $("cfg-bili-reply-provider");
      if (sel) sel.value = String(value || "").trim();
    } else if (path === "proactive.browse_platforms" && Array.isArray(value)) {
      const plats = new Set(value.map((x) => String(x || "").trim()));
      const dy = $("cfg-browse-douyin");
      const bl = $("cfg-browse-bilibili");
      if (dy) dy.checked = plats.size === 0 || plats.has("douyin");
      if (bl) bl.checked = plats.size === 0 || plats.has("bilibili");
      syncSettingsToggleRows();
    } else if (path === "proactive.bili_zone_names") {
      applyBiliZoneNamesToForm(value);
      syncSettingsToggleRows();
    } else if (path === "understanding.fallback_provider_ids" && Array.isArray(value)) {
      state.settingsFallbackProviders = [...value];
      renderFallbackProvidersPicker();
    } else if (path === "companion.target_user_ids" && Array.isArray(value)) {
      state.settingsCompanionTargets = normalizeCompanionTargetIdList(value);
      renderCompanionTargetsPicker();
    } else if (path === "decision.enabled_scenes" && Array.isArray(value)) {
      state.settingsDecisionScenes = normalizeDecisionScenes(value);
      renderDecisionScenesPicker();
    }
  }

  function applyQuickConfigResponse(patch, serverConfig, { refreshForm = true } = {}) {
    const nextCfg = normalizeConfigShape(serverConfig);
    state.config = nextCfg;
    if (!state.settingsDirty || !state.configSnapshot) {
      state.configSnapshot = deepClone(nextCfg);
      if (refreshForm) {
        populateSettingsForm(nextCfg);
      }
      return;
    }
    const currentFormPayload = collectSettingsPayload();
    const touchedPaths = [];
    if (patch && typeof patch === "object") {
      for (const [sec, fields] of Object.entries(patch)) {
        if (!fields || typeof fields !== "object") continue;
        for (const key of Object.keys(fields)) {
          touchedPaths.push(`${sec}.${key}`);
        }
      }
    } else {
      for (const [sec, fields] of Object.entries(nextCfg || {})) {
        if (!fields || typeof fields !== "object") continue;
        for (const [key, val] of Object.entries(fields)) {
          const path = `${sec}.${key}`;
          if (!settingsValuesEqual(path, val, getNested(state.configSnapshot, path, undefined))) {
            touchedPaths.push(path);
          }
        }
      }
    }
    for (const path of touchedPaths) {
      const oldSnapVal = getNested(state.configSnapshot, path, undefined);
      const newServerVal = getNested(nextCfg, path, undefined);
      const curFormVal = getNested(currentFormPayload, path, undefined);
      const formWasCleanForKey = curFormVal === undefined || settingsValuesEqual(path, curFormVal, oldSnapVal);
      if (formWasCleanForKey) {
        setNested(state.configSnapshot, path, deepClone(newServerVal));
        syncTab05ControlFromConfig(path, newServerVal);
      }
    }
    recomputeSettingsDirty();
  }

  /* ========================================================================
     12. QR Login Modal (Douyin + Bilibili Unified Lifecycle)
     ======================================================================== */

  function clearQrTimers() {
    if (state.qr.pollTimer) {
      window.clearTimeout(state.qr.pollTimer);
      state.qr.pollTimer = null;
    }
    if (state.qr.countdownTimer) {
      window.clearInterval(state.qr.countdownTimer);
      state.qr.countdownTimer = null;
    }
    if (state.qr.loadingTimer) {
      window.clearInterval(state.qr.loadingTimer);
      state.qr.loadingTimer = null;
    }
  }

  function setQrRefreshBusy(busy) {
    state.qr.loadingInFlight = Boolean(busy);
    const btn = $("btn-qr-refresh");
    if (btn) {
      btn.disabled = Boolean(busy);
      const isLink = state.qr.mode === "link";
      btn.textContent = busy
        ? (isLink ? "获取中…" : "生成中…")
        : (isLink ? "重新获取链接" : "重新获取二维码");
    }
    const overlayBtn = $("btn-qr-refresh-overlay");
    if (overlayBtn) {
      overlayBtn.disabled = Boolean(busy);
    }
  }

  function copyTextInSandbox(text, sourceInputEl = null) {
    const val = String(text || "");
    if (!val) return false;
    let copied = false;
    // Synchronous selection + execCommand('copy') works reliably inside AstrBot's sandboxed iframe
    if (sourceInputEl && typeof sourceInputEl.select === "function" && sourceInputEl.value === val) {
      try {
        sourceInputEl.focus();
        sourceInputEl.select();
        if (typeof sourceInputEl.setSelectionRange === "function") {
          sourceInputEl.setSelectionRange(0, val.length);
        }
        copied = Boolean(document.execCommand("copy"));
      } catch (_err) {
        copied = false;
      }
    }
    if (!copied) {
      let tempEl = null;
      try {
        tempEl = document.createElement("textarea");
        tempEl.value = val;
        tempEl.setAttribute("readonly", "");
        tempEl.style.position = "fixed";
        tempEl.style.top = "-9999px";
        tempEl.style.left = "-9999px";
        tempEl.style.opacity = "0";
        document.body.appendChild(tempEl);
        tempEl.focus();
        tempEl.select();
        tempEl.setSelectionRange(0, val.length);
        copied = Boolean(document.execCommand("copy"));
      } catch (_err) {
        copied = false;
      } finally {
        if (tempEl && tempEl.parentNode) tempEl.parentNode.removeChild(tempEl);
      }
    }
    if (copied) return true;
    // Fallback to async Clipboard API only when execCommand returns false
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(val).catch(() => {});
    }
    if (sourceInputEl && typeof sourceInputEl.select === "function") {
      try {
        sourceInputEl.focus();
        sourceInputEl.select();
        if (typeof sourceInputEl.setSelectionRange === "function") {
          sourceInputEl.setSelectionRange(0, val.length);
        }
      } catch (_err) {
        // ignore selection errors
      }
    }
    return false;
  }

  function handleCopyShareUrl(rawUrl, btnEl = null) {
    const url = safeHttpUrl(rawUrl);
    if (!url) return;
    const ok = copyTextInSandbox(url, null);
    if (ok) {
      showToast("已复制原视频链接，可粘贴到外部浏览器打开", "success", 2600);
      if (btnEl) {
        const origLabel = btnEl.dataset.origLabel || btnEl.textContent || "复制原链接";
        btnEl.dataset.origLabel = origLabel;
        btnEl.textContent = "已复制";
        btnEl.classList.add("is-copied");
        if (btnEl._copyResetTimer) window.clearTimeout(btnEl._copyResetTimer);
        btnEl._copyResetTimer = window.setTimeout(() => {
          if (btnEl.isConnected) {
            btnEl.textContent = origLabel;
            btnEl.classList.remove("is-copied");
          }
        }, 1600);
      }
      return;
    }
    showToast(`复制受限，请手动复制原链接：${url}`, "info", 4800);
  }

  function dataUriToBlob(dataUri) {
    const raw = String(dataUri || "");
    const m = raw.match(/^data:([^;,]+);base64,(.+)$/i);
    if (!m) return null;
    try {
      const mime = m[1] || "image/png";
      const bin = atob(m[2]);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i += 1) {
        bytes[i] = bin.charCodeAt(i);
      }
      return new Blob([bytes], { type: mime });
    } catch (_err) {
      return null;
    }
  }

  function detectImportFormatLabel(rawText) {
    const text = String(rawText || "").trim();
    if (!text) return "";
    if (/^\s*curl\b/i.test(text) || /Invoke-WebRequest\b/i.test(text) || /System\.Net\.Cookie/i.test(text)) {
      return "已识别：cURL 命令";
    }
    if (/^#\s*(?:Netscape|HTTP Cookie)/im.test(text) || /^#HttpOnly_/im.test(text) || /^[^\s#]+\t(?:TRUE|FALSE)\t\/[^\t]*\t(?:TRUE|FALSE)\t/im.test(text)) {
      return "已识别：浏览器凭证文件 (.txt)";
    }
    if ((text.startsWith("[") && text.endsWith("]")) || (text.startsWith("{") && text.endsWith("}"))) {
      try {
        const parsed = JSON.parse(text);
        if (Array.isArray(parsed) || (parsed && typeof parsed === "object")) {
          return "已识别：JSON 凭证";
        }
      } catch (_err) {
        // fall through
      }
    }
    if (text.includes("=")) {
      return "已识别：凭证文本";
    }
    return "";
  }

  function updateQrImportFormatBadge(rawText) {
    const pill = $("qr-import-format-pill");
    if (!pill) return;
    const label = detectImportFormatLabel(rawText);
    if (!label) {
      pill.hidden = true;
      pill.textContent = "";
      pill.className = "mini-badge";
      return;
    }
    pill.textContent = label;
    pill.className = "mini-badge is-running";
    pill.hidden = false;
  }

  function handleDownloadQrImage() {
    if (!state.qr.qrDataUri) {
      showToast("二维码尚未生成，请稍候", "warning");
      return;
    }
    const blob = dataUriToBlob(state.qr.qrDataUri);
    if (!blob) {
      showToast("无法导出二维码图片，请尝试截图或发到 QQ", "warning");
      return;
    }
    const ext = blob.type.includes("svg") ? "svg" : "png";
    const filename = `${state.qr.platform || "video"}-login-qr.${ext}`;
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1500);
    showToast("已开始保存二维码图片，可在手机相册中扫一扫登录", "success", 2800);
  }

  async function handlePushQrToQq() {
    if (state.qr.pushInFlight) return;
    if (!state.qr.sessionId) {
      showToast("当前没有有效的登录二维码，请先等待生成或刷新", "warning");
      return;
    }
    const btn = $("btn-qr-push-qq");
    state.qr.pushInFlight = true;
    const origText = btn ? btn.textContent : "发到我的 QQ";
    if (btn) {
      btn.disabled = true;
      btn.textContent = "发送中…";
    }
    try {
      const res = await apiPost(
        "auth/qr/push-qq",
        { platform: state.qr.platform, session_id: state.qr.sessionId },
        20000
      );
      showToast(res?.message || "已发送登录二维码到你的 QQ，请在手机上长按识别或点链接登录", "success", 4200);
    } catch (err) {
      showToast(extractErrorMessage(err, "发送到 QQ 失败，请检查 QQ 绑定状态后重试"), "error", 4500);
    } finally {
      state.qr.pushInFlight = false;
      if (btn) {
        btn.disabled = false;
        btn.textContent = origText;
      }
    }
  }

  function handleQrImportFileObject(file) {
    if (!file) return;
    if (file.size > 2 * 1024 * 1024) {
      showToast("文件过大（超过 2 MB），请确认选择的是导出的凭证文件", "warning");
      return;
    }
    file.text().then((content) => {
      const input = $("qr-emergency-input");
      if (input) {
        input.value = String(content || "").trim();
        updateQrImportFormatBadge(input.value);
      }
      showToast(`已读取「${file.name}」，点击「验证并导入」即可登录`, "info", 2800);
    }).catch((err) => {
      showToast(extractErrorMessage(err, "读取凭证文件失败，请尝试复制内容直接粘贴"), "error");
    });
  }

  function openDouyinEmergencyImportIfAvailable(_platform) {
    state.qr.hasErrorOrCaptcha = true;
    const emDetails = $("qr-emergency-details");
    if (emDetails) {
      emDetails.hidden = false;
      emDetails.open = true;
    }
    applyQrModeUi();
  }

  function setQrStatus(text, dotState = "waiting") {
    const statusText = $("qr-status-text");
    if (statusText) statusText.textContent = text;
    const dot = $("qr-status-dot");
    if (dot) {
      dot.className = "pulse-dot";
      if (dotState === "success") dot.classList.add("is-success");
      else if (dotState === "warning") dot.classList.add("is-warning");
      else if (dotState === "danger") dot.classList.add("is-danger");
    }
    const bar = $("qr-status-bar") || statusText?.closest(".qr-status-bar");
    if (bar) {
      bar.classList.remove("is-success", "is-warning", "is-danger");
      if (dotState === "success") bar.classList.add("is-success");
      else if (dotState === "warning") bar.classList.add("is-warning");
      else if (dotState === "danger") bar.classList.add("is-danger");
    }
  }

  function isDouyinEffectiveHeadless() {
    const dy = state.status?.accounts?.douyin;
    if (dy && typeof dy.effective_headless === "boolean") {
      return dy.effective_headless;
    }
    return Boolean(getNested(state.config, "browser.headless", false));
  }

  function applyQrModeUi() {
    const mode = state.qr.mode || "link";
    const isDy = state.qr.platform === "douyin";
    const isLink = mode === "link";
    const isQr = mode === "qr";
    const isImport = mode === "import";
    const hasQrImg = Boolean(state.qr.qrDataUri);
    const hasUrl = Boolean(state.qr.qrUrl);
    const loading = Boolean(state.qr.loadingInFlight);
    const hasErr = Boolean(state.qr.hasErrorOrCaptcha);
    const manualVerify = Boolean(isDy && state.qr.manualVerifyRequired);
    const headlessEnv = Boolean(isDy && (isDouyinEffectiveHeadless() || state.qr.headlessBlocked));

    const tabsWrap = $("qr-mode-tabs");
    if (tabsWrap) {
      tabsWrap.querySelectorAll("[data-qr-mode]").forEach((btn) => {
        const active = btn.dataset.qrMode === mode;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
    }

    const guideEl = $("qr-guide-text");
    if (guideEl) {
      if (manualVerify && !isImport) {
        guideEl.textContent = "已为你保持本机抖音浏览器窗口打开，请亲自完成官方安全验证，完成后本页将自动同步登录";
      } else if (isLink) {
        guideEl.textContent = isDy
          ? "默认推荐：复制授权链接或点「发到我的 QQ」，单手机也能快速完成抖音登录"
          : "默认推荐：复制登录链接到手机浏览器打开即可确认登录（支持远程服务器与单手机）";
      } else if (isQr) {
        guideEl.textContent = isDy
          ? "打开手机抖音 App（建议使用专用小号）扫一扫，或保存二维码图到相册识码"
          : "打开手机哔哩哔哩 App 扫一扫下方二维码，或保存二维码图到相册识码";
      } else {
        guideEl.textContent = isDy
          ? "免扫码免图形验证：在本机桌面浏览器登录抖音后，用 F12「复制为 cURL」或拖入完整凭证文件（.txt / .json）一键导入"
          : "免扫码登录：拖入 B 站凭证文件（.txt / .json）或粘贴 F12 复制为 cURL，导入前自动在线验活";
      }
    }

    const headlessNotice = $("qr-headless-notice");
    if (headlessNotice) {
      headlessNotice.hidden = !headlessEnv;
    }

    const manualCard = $("qr-manual-verify-card");
    if (manualCard) {
      manualCard.hidden = !(manualVerify && !isImport);
    }

    const importTip = $("qr-import-httponly-tip");
    if (importTip) {
      importTip.innerHTML = isDy
        ? "<strong>导入小贴士：</strong>请在本机桌面浏览器登录抖音网页版后，按 F12 打开「网络（Network）」面板，右键任意已登录请求选择「复制为 cURL」粘贴到下方，或拖入浏览器扩展导出的完整凭证文件（.txt / .json）。<strong>切勿</strong>在浏览器控制台运行脚本读取页面键值——核心登录字段受浏览器 HttpOnly 保护，控制台读不到完整会话。"
        : "<strong>导入小贴士：</strong>请在桌面浏览器登录哔哩哔哩网页版后，按 F12 打开「网络（Network）」面板右键已登录请求「复制为 cURL」粘贴到下方，或拖入浏览器扩展导出的完整凭证文件（.txt / .json）。<strong>切勿</strong>从控制台脚本读取页面键值——核心登录字段受 HttpOnly 保护，控制台读不到完整会话。";
    }

    const linkLoading = $("qr-link-loading");
    if (linkLoading) linkLoading.hidden = !(isLink && loading && !manualVerify);

    const linkBox = $("qr-link-box");
    const deepBtn = $("btn-qr-copy-deeplink");
    const linkSteps = $("qr-link-steps");
    const linkHint = $("qr-link-hint");
    if (linkBox) linkBox.hidden = !(isLink && !loading && !manualVerify && hasUrl);
    if (deepBtn) deepBtn.hidden = !(!isDy && Boolean(state.qr.appDeepLink));
    if (linkSteps) {
      linkSteps.textContent = isDy
        ? "① 复制链接到手机浏览器尝试唤起抖音 App → ② 若系统浏览器拦截唤起，可点下方「发到我的 QQ」或切到「二维码扫码」存图识别"
        : "① 点「一键复制登录链接」 → ② 粘贴到手机自带浏览器打开（自动唤起 B 站 App）点「确认登录」，支持远程服务器与单手机";
    }
    if (linkHint) {
      linkHint.textContent = isDy
        ? "远程 VPS 与单手机均适用：也可直接点「发到我的 QQ」长按识别二维码"
        : "支持远程服务器与单手机：确认后本页面会自动同步登录状态";
    }

    const stage = $("qr-stage");
    const loadingBox = $("qr-loading");
    const imgFrame = $("qr-image-frame");
    if (stage) stage.hidden = !(isQr && !manualVerify && (loading || hasQrImg));
    if (loadingBox) loadingBox.hidden = !(isQr && !manualVerify && loading);
    if (imgFrame) imgFrame.hidden = !(isQr && !manualVerify && !loading && hasQrImg);

    const statusBar = $("qr-status-bar");
    if (statusBar) statusBar.hidden = isImport && !hasErr && !manualVerify;

    const countdownWrap = $("qr-countdown-wrap");
    if (countdownWrap) {
      countdownWrap.hidden = !((isLink || isQr) && !loading && (hasUrl || hasQrImg || manualVerify) && state.qr.expiresAt > 0 && !hasErr);
    }

    const actions = $("qr-actions");
    const refreshBtn = $("btn-qr-refresh");
    const dlBtn = $("btn-qr-download");
    const qqBtn = $("btn-qr-push-qq");
    if (actions) actions.hidden = isImport;
    if (refreshBtn) {
      refreshBtn.disabled = loading;
      refreshBtn.textContent = loading
        ? (isLink ? "获取中…" : "生成中…")
        : (manualVerify ? "重新发起登录" : (isLink ? "重新获取链接" : "重新获取二维码"));
    }
    if (dlBtn) dlBtn.hidden = !(isQr && !loading && !manualVerify && hasQrImg);
    if (qqBtn) qqBtn.hidden = !((isLink || isQr) && !loading && !manualVerify && Boolean(state.qr.sessionId));

    const emDetails = $("qr-emergency-details");
    if (emDetails) {
      const showImport = isImport || hasErr;
      emDetails.hidden = !showImport;
      emDetails.classList.toggle("is-standalone-pane", isImport);
      if (showImport) emDetails.open = true;
    }
  }

  function setQrMode(mode) {
    const valid = mode === "qr" || mode === "import" ? mode : "link";
    state.qr.mode = valid;
    applyQrModeUi();
    if (
      state.qr.open
      && (valid === "link" || valid === "qr")
      && !state.qr.sessionStarted
      && !state.qr.loadingInFlight
      && !state.qr.sessionId
      && !state.qr.hasErrorOrCaptcha
    ) {
      state.qr.sessionStarted = true;
      startQrSession(false);
    }
  }

  function resetQrActionExtras() {
    state.qr.qrDataUri = "";
    state.qr.qrUrl = "";
    state.qr.appDeepLink = "";
    state.qr.sessionId = "";
    state.qr.expiresAt = 0;
    state.qr.hasErrorOrCaptcha = false;
    state.qr.manualVerifyRequired = false;
    state.qr.headlessBlocked = false;
    const qqBtn = $("btn-qr-push-qq");
    if (qqBtn) {
      qqBtn.disabled = false;
      qqBtn.textContent = "发到我的 QQ";
    }
    const linkInput = $("qr-link-input");
    if (linkInput) linkInput.value = "";
  }

  function openQrModal(platform) {
    const isDy = platform === "douyin";
    const dyHeadless = isDy && isDouyinEffectiveHeadless();
    clearQrTimers();
    resetQrActionExtras();
    state.qr.open = true;
    state.qr.platform = isDy ? "douyin" : "bilibili";
    state.qr.mode = dyHeadless ? "import" : "link";
    state.qr.sessionStarted = !dyHeadless;
    state.qr.autoRefreshCount = 0;
    state.qr.runToken += 1;
    setQrRefreshBusy(false);

    const tag = $("qr-platform-tag");
    tag.className = `platform-tag ${isDy ? "tag-douyin" : "tag-bilibili"}`;
    tag.textContent = isDy ? "抖音" : "哔哩哔哩";
    $("qr-modal-title").textContent = isDy ? "抖音登录" : "哔哩哔哩登录";

    const emDetails = $("qr-emergency-details");
    if (emDetails) {
      emDetails.open = dyHeadless;
      emDetails.hidden = !dyHeadless;
      emDetails.classList.toggle("is-standalone-pane", dyHeadless);
    }
    const guideEl = $("qr-import-guide");
    if (guideEl) {
      guideEl.textContent = isDy
        ? "支持拖入抖音网页版导出的完整凭证文件（.txt / .json）或粘贴 F12 复制为 cURL，免扫码免图形验证。"
        : "支持拖入 B 站网页版导出的完整凭证文件（.txt / .json）或粘贴 F12 复制为 cURL，导入前会自动在线验活。";
    }
    const biliRefWrap = $("qr-bili-refresh-wrap");
    if (biliRefWrap) biliRefWrap.hidden = isDy;
    const biliRefInput = $("qr-bili-refresh-input");
    if (biliRefInput) biliRefInput.value = "";
    $("qr-emergency-input").value = "";
    updateQrImportFormatBadge("");

    applyQrModeUi();
    $("qr-modal").hidden = false;
    if (!dyHeadless) {
      startQrSession(false);
    }
  }

  function closeQrModal() {
    state.qr.open = false;
    state.qr.runToken += 1;
    clearQrTimers();
    setQrRefreshBusy(false);
    resetQrActionExtras();
    $("qr-modal").hidden = true;
  }

  async function startQrSession(isAutoRefresh) {
    clearQrTimers();
    const token = ++state.qr.runToken;
    const platform = state.qr.platform;
    const isDy = platform === "douyin";

    resetQrActionExtras();
    setQrRefreshBusy(true);
    $("qr-overlay").hidden = true;
    applyQrModeUi();

    const loadingTextEl = $("qr-loading-text");
    const linkLoadingTextEl = $("qr-link-loading-text");
    if (isDy) {
      let elapsedSec = 0;
      const updateDyProgress = () => {
        if (!state.qr.open || state.qr.runToken !== token) return;
        const linkMsg = elapsedSec >= 2
          ? `正在获取抖音登录链接（首次启动内置浏览器约需 10–25 秒，已等待 ${elapsedSec} 秒）…`
          : "正在获取抖音登录链接…";
        const qrMsg = `正在启动内置浏览器并加载抖音二维码（首次约需 10–25 秒，已等待 ${elapsedSec} 秒）…`;
        if (linkLoadingTextEl) linkLoadingTextEl.textContent = linkMsg;
        if (loadingTextEl) loadingTextEl.textContent = qrMsg;
        setQrStatus(state.qr.mode === "link" ? linkMsg : qrMsg, "waiting");
      };
      updateDyProgress();
      state.qr.loadingTimer = window.setInterval(() => {
        elapsedSec += 1;
        updateDyProgress();
      }, 1000);
    } else {
      const linkInitMsg = isAutoRefresh ? "登录链接已过期，正在自动刷新…" : "正在获取登录链接…";
      const qrInitMsg = isAutoRefresh ? "二维码已过期，正在自动刷新…" : "正在生成二维码…";
      if (linkLoadingTextEl) linkLoadingTextEl.textContent = linkInitMsg;
      if (loadingTextEl) loadingTextEl.textContent = qrInitMsg;
      setQrStatus(state.qr.mode === "link" ? linkInitMsg : qrInitMsg, "waiting");
    }

    const startEp = isDy ? "auth/douyin/qr/start" : "auth/bilibili/qr/start";
    const startTimeout = isDy ? 55000 : 20000;

    try {
      const res = await apiPost(startEp, {}, startTimeout);
      if (!state.qr.open || state.qr.runToken !== token) return;
      clearQrTimers();

      if (res?.status === "logged_in") {
        setQrRefreshBusy(false);
        const alreadyMsg = isDy
          ? "检测到抖音账号已登录，如需切换账号请先点击「退出登录」"
          : "检测到哔哩哔哩账号已登录，如需切换账号请先点击「退出登录」";
        setQrStatus(alreadyMsg, "success");
        applyQrModeUi();
        showToast(alreadyMsg, "info", 4200);
        await refreshAll(true);
        if (state.activeTab === "wizard") loadFriends();
        window.setTimeout(() => {
          if (state.qr.runToken === token) closeQrModal();
        }, 1600);
        return;
      }

      if (res?.status === "manual_verify_required") {
        state.qr.sessionId = String(res.session_id || "");
        state.qr.qrDataUri = safeQrDataUri(res?.qr_data_uri) || "";
        state.qr.qrUrl = String(res?.qr_url || "").trim();
        state.qr.manualVerifyRequired = true;
        state.qr.totalSeconds = Math.max(30, Number(res.expires_in_s || 180));
        state.qr.expiresAt = Date.now() + state.qr.totalSeconds * 1000;
        setQrRefreshBusy(false);
        applyQrModeUi();
        setQrStatus(
          res.message || "抖音浏览器窗口已弹出官方安全验证，请在弹出的窗口中手动完成验证并扫码登录，本页正在持续检测…",
          "warning"
        );
        startQrCountdown(token);
        scheduleQrPoll(token);
        return;
      }

      if (res?.status === "headless_captcha") {
        setQrRefreshBusy(false);
        state.qr.manualVerifyRequired = false;
        state.qr.headlessBlocked = true;
        state.qr.mode = "import";
        setQrStatus(
          res.message || "当前为无头/服务器环境，抖音触发了官方图形验证且无法弹窗操作，请使用下方凭证 / 文件导入。",
          "warning"
        );
        openDouyinEmergencyImportIfAvailable(platform);
        return;
      }

      if (res?.status === "captcha") {
        setQrRefreshBusy(false);
        state.qr.manualVerifyRequired = false;
        setQrStatus(res.message || "触发了安全验证，建议稍后重试或使用下方凭证导入", "warning");
        openDouyinEmergencyImportIfAvailable(platform);
        return;
      }

      const qrSrc = safeQrDataUri(res?.qr_data_uri);
      const qrUrl = String(res?.qr_url || "").trim();
      if (!qrSrc && !qrUrl) {
        throw new Error(res?.message || "未获取到有效的登录链接或二维码，请稍后重试");
      }

      state.qr.sessionId = String(res.session_id || "");
      state.qr.qrDataUri = qrSrc || "";
      state.qr.qrUrl = qrUrl;
      state.qr.appDeepLink = String(res?.app_deep_link || "").trim();
      state.qr.totalSeconds = Math.max(30, Number(res.expires_in_s || 180));
      state.qr.expiresAt = Date.now() + state.qr.totalSeconds * 1000;

      if (qrSrc) $("qr-image").src = qrSrc;
      const linkInput = $("qr-link-input");
      if (linkInput) linkInput.value = qrUrl;
      $("qr-overlay").hidden = true;

      let statusMsg = res.message || (state.qr.mode === "link" ? "已生成登录链接，等待手机确认登录…" : "等待手机扫码…");
      // Smart auto-fallback: if backend returned only QR PNG without qr_url, switch to qr mode seamlessly
      if (state.qr.mode === "link" && !qrUrl && qrSrc) {
        state.qr.mode = "qr";
        statusMsg = "当前仅获取到二维码图，已自动切换为扫码 / 存图模式";
      }

      setQrRefreshBusy(false);
      applyQrModeUi();
      setQrStatus(statusMsg, "waiting");
      startQrCountdown(token);
      scheduleQrPoll(token);
    } catch (err) {
      if (!state.qr.open || state.qr.runToken !== token) return;
      clearQrTimers();
      setQrRefreshBusy(false);
      setQrStatus(extractErrorMessage(err, "获取登录链接失败，请点击下方重试或使用凭证导入"), "danger");
      openDouyinEmergencyImportIfAvailable(platform);
    } finally {
      if (state.qr.runToken === token || !state.qr.open) {
        setQrRefreshBusy(false);
        if (state.qr.open) applyQrModeUi();
      }
    }
  }

  function startQrCountdown(token) {
    const update = () => {
      if (!state.qr.open || state.qr.runToken !== token) return;
      const remainSec = Math.max(0, Math.ceil((state.qr.expiresAt - Date.now()) / 1000));
      const pct = Math.max(0, Math.min(100, (remainSec / state.qr.totalSeconds) * 100));
      $("qr-countdown-bar").style.width = `${pct}%`;
      $("qr-countdown-text").textContent = remainSec > 0 ? `剩余 ${remainSec} 秒` : "二维码已过期";
      if (remainSec <= 0) {
        handleQrExpired(token);
      }
    };
    update();
    state.qr.countdownTimer = window.setInterval(update, 1000);
  }

  function handleQrExpired(token) {
    if (!state.qr.open || state.qr.runToken !== token) return;
    clearQrTimers();
    if (state.qr.autoRefreshCount < 2) {
      state.qr.autoRefreshCount += 1;
      startQrSession(true);
    } else {
      $("qr-overlay-text").textContent = "二维码已过期";
      $("qr-overlay").hidden = false;
      setQrStatus("二维码已过期，点击刷新重新获取", "warning");
    }
  }

  function scheduleQrPoll(token) {
    state.qr.pollTimer = window.setTimeout(() => pollQrOnce(token), 2000);
  }

  async function pollQrOnce(token) {
    if (!state.qr.open || state.qr.runToken !== token) return;
    const platform = state.qr.platform;
    const pollEp = platform === "douyin" ? "auth/douyin/qr/poll" : "auth/bilibili/qr/poll";

    try {
      const res = await apiGet(pollEp, { session_id: state.qr.sessionId }, 15000);
      if (!state.qr.open || state.qr.runToken !== token) return;

      const st = String(res?.status || "waiting");
      if (st === "logged_in") {
        clearQrTimers();
        state.qr.manualVerifyRequired = false;
        state.qr.headlessBlocked = false;
        const nick = res?.account?.nickname ? `（${res.account.nickname}）` : "";
        setQrStatus(`登录成功${nick}！正在同步账号信息…`, "success");
        showToast(`${labelPlatform(platform)}登录成功${nick}`, "success");
        if (String(res?.dm_warning || "").trim()) {
          showToast(String(res.dm_warning).trim(), "warning", 6500);
        }
        await refreshAll(true);
        loadFriends();
        window.setTimeout(() => {
          if (state.qr.runToken === token) closeQrModal();
        }, 1000);
        return;
      }

      if (st === "manual_verify_required") {
        state.qr.manualVerifyRequired = true;
        applyQrModeUi();
        setQrStatus(
          res?.message || "抖音浏览器窗口已弹出官方安全验证，请在弹出的窗口中手动完成验证并扫码登录，本页正在持续检测…",
          "warning"
        );
        scheduleQrPoll(token);
        return;
      }

      if (st === "headless_captcha") {
        clearQrTimers();
        state.qr.manualVerifyRequired = false;
        state.qr.headlessBlocked = true;
        state.qr.mode = "import";
        $("qr-overlay-text").textContent = "无头环境触发验证";
        $("qr-overlay").hidden = false;
        setQrStatus(
          res?.message || "当前为无头/服务器环境，抖音触发了官方图形验证且无法弹窗操作，请使用下方凭证 / 文件导入。",
          "warning"
        );
        openDouyinEmergencyImportIfAvailable(platform);
        return;
      }

      if (st === "scanned") {
        setQrStatus(res?.message || "已扫码！请在手机上点击确认登录", "warning");
        scheduleQrPoll(token);
        return;
      }

      if (st === "expired") {
        handleQrExpired(token);
        return;
      }

      if (st === "captcha") {
        clearQrTimers();
        state.qr.manualVerifyRequired = false;
        $("qr-overlay-text").textContent = "触发安全验证";
        $("qr-overlay").hidden = false;
        setQrStatus(res?.message || "触发了平台安全验证，请稍后再试或使用下方凭证导入", "warning");
        openDouyinEmergencyImportIfAvailable(platform);
        return;
      }

      if (st === "error") {
        clearQrTimers();
        state.qr.manualVerifyRequired = false;
        setQrStatus(res?.message || "扫码状态检查遇到错误，请刷新重试", "danger");
        openDouyinEmergencyImportIfAvailable(platform);
        return;
      }

      // still waiting
      if (state.qr.manualVerifyRequired) {
        state.qr.manualVerifyRequired = false;
        applyQrModeUi();
      }
      if (res?.message) setQrStatus(res.message, "waiting");
      scheduleQrPoll(token);
    } catch (_err) {
      if (!state.qr.open || state.qr.runToken !== token) return;
      // Soft retry on transient poll hiccup while QR is still valid
      if (Date.now() < state.qr.expiresAt) {
        scheduleQrPoll(token);
      } else {
        handleQrExpired(token);
      }
    }
  }

  /* ========================================================================
     13. Interactive Actions (Logout, Toggle DM, Select Model/Friend, Presets, Watch)
     ======================================================================== */

  function formatDouyinAccountView(dy) {
    const loggedIn = Boolean(dy?.logged_in);
    const nick = String(dy?.nickname || "").trim();
    const uid = String(dy?.uid || "").trim();
    const verified = typeof dy?.verified === "boolean" ? dy.verified : Boolean(nick || uid);
    let pillCls = "status-pill pill-neutral";
    let pillText = "未登录";
    if (dy?.captcha_tripped) {
      pillCls = "status-pill pill-warning";
      pillText = "安全冷却中";
    } else if (loggedIn && verified) {
      pillCls = "status-pill pill-success";
      pillText = "已登录 · 已核验";
    } else if (loggedIn) {
      pillCls = "status-pill pill-warning";
      pillText = "已导入 · 待核验";
    }
    const loggedName = nick
      ? (uid && !nick.includes(uid) ? `${nick}（UID ${uid}）` : nick)
      : "已导入抖音凭证（未获取到用户名）";
    const cdpActive = Boolean(dy?.cdp_mode) && Boolean(dy?.cdp_connected);
    const remSec = Number(dy?.captcha_remaining_s || 0);
    const cooldownRem = remSec > 0 ? `（约 ${formatCountdown(remSec)} 后自动恢复）` : "";
    const cooldownStatus = `安全冷却保护中${cooldownRem}：仅暂停抖音自动刷片与抖音私信；粘贴抖音链接看片、抖音热榜与 B 站均正常可用`;
    const defaultLoggedStatus = verified
      ? (cdpActive ? "已接管本机浏览器并在线核验（账号在线，可用于刷抖音与私信）" : "已在线核验（账号在线，可用于刷抖音与私信）")
      : "已导入登录凭证（尚未在线核验用户名，可点「刷新状态」复核或点「退出登录」清除）";
    const fallbackStatus = dy?.captcha_tripped
      ? cooldownStatus
      : (loggedIn ? defaultLoggedStatus : (cdpActive ? "已接管本机浏览器，请在本机浏览器登录抖音后刷新状态" : "建议使用专用小号扫码并与自己互关"));
    return {
      loggedIn,
      verified,
      avatarFallback: nick || "抖",
      pillCls,
      pillText,
      overviewName: loggedIn ? loggedName : "尚未登录抖音账号",
      wizardName: loggedIn ? loggedName : "暂未登录抖音",
      overviewStatus: dy?.status_text || fallbackStatus,
      wizardStatus: dy?.status_text || (dy?.captcha_tripped
        ? cooldownStatus
        : (loggedIn ? defaultLoggedStatus : "请用专用小号扫码并与自己互关，保护主号且私信更稳定")),
    };
  }

  function setLogoutButtonsBusy(platform, busy) {
    const key = platform === "douyin" ? "douyin" : "bilibili";
    state.logoutInFlight[key] = Boolean(busy);
    const ids = key === "douyin"
      ? ["btn-dy-logout", "btn-wiz-dy-logout"]
      : ["btn-bili-logout", "btn-wiz-bili-logout"];
    for (const id of ids) {
      const btn = $(id);
      if (!btn) continue;
      btn.disabled = Boolean(busy);
      btn.textContent = busy ? "退出中…" : "退出登录";
    }
  }

  async function handleLogout(platform) {
    const key = platform === "douyin" ? "douyin" : "bilibili";
    if (state.logoutInFlight[key]) return;
    const label = labelPlatform(key);
    const ok = await askConfirm(
      `退出${label}账号`,
      `确定要退出当前的${label}登录状态吗？退出后私信将暂停，随时可以重新登录。`,
      "确认退出"
    );
    if (!ok) return;

    setLogoutButtonsBusy(key, true);
    try {
      await apiPost(key === "douyin" ? "auth/douyin/logout" : "auth/bilibili/logout", {}, 30000);
      showToast(`已退出${label}账号`, "info");
      await refreshAll(true);
      if (state.activeTab === "wizard") loadFriends();
    } catch (err) {
      showToast(extractErrorMessage(err, "退出失败，请重试"), "error");
    } finally {
      setLogoutButtonsBusy(key, false);
    }
  }

  async function handleEmergencyImport(textareaEl, btnEl, platform = "douyin", refreshInputEl = null) {
    const raw = String(textareaEl?.value || "").trim();
    if (!raw) {
      showToast("请先粘贴网页登录凭证或选择凭证文件", "warning");
      return;
    }
    const isBili = platform === "bilibili";
    const refreshVal = isBili ? String(refreshInputEl?.value || "").trim() : "";
    btnEl.disabled = true;
    const orig = btnEl.textContent;
    btnEl.textContent = "正在验证…";
    try {
      const res = isBili
        ? await apiPost("auth/bilibili/cookie", { cookie_str: raw, refresh_token: refreshVal }, 25000)
        : await apiPost("auth/douyin/cookie", { cookie_str: raw, raw_cookie: raw }, 35000);
      if (!res || res.ok === false) {
        showToast(res?.message || "未能核验有效登录状态，请确认导入内容完整且未过期", "warning", 4200);
        return;
      }
      textareaEl.value = "";
      if (refreshInputEl) refreshInputEl.value = "";
      updateQrImportFormatBadge("");
      const importedNick = String(res?.account?.nickname || "").trim();
      const successMsg = !isBili
        ? (importedNick ? `抖音登录已核验：${importedNick}` : (res.message || "已导入抖音登录凭证，请刷新状态核验用户名"))
        : (res.message || (importedNick ? `B 站账号导入成功：${importedNick}` : "B 站账号导入成功"));
      showToast(successMsg, "success", 3800);
      if (String(res?.dm_warning || "").trim()) {
        showToast(String(res.dm_warning).trim(), "warning", 6500);
      }
      if (state.qr.open) closeQrModal();
      await refreshAll(true);
      if (state.activeTab === "wizard" && !res?.cached_offline) {
        loadFriends();
      }
    } catch (err) {
      showToast(extractErrorMessage(err, "导入未通过，请核对凭证内容是否完整且仍处于登录状态"), "error", 4500);
    } finally {
      btnEl.disabled = false;
      btnEl.textContent = orig;
    }
  }

  function handleQrEmergencyImport() {
    return handleEmergencyImport(
      $("qr-emergency-input"),
      $("btn-qr-emergency-submit"),
      state.qr.platform,
      $("qr-bili-refresh-input")
    );
  }

  async function handleToggleDm(platform, enable, checkboxEl) {
    if (platform !== "douyin") {
      showToast("B站已统一在 QQ 内完成双向分享与观看，不再启用独立私信通道", "info");
      return;
    }
    const payload = { platform: "douyin", enable: Boolean(enable) };
    if (state.selectedDyFriend) {
      payload.watched_friend = state.selectedDyFriend;
    }

    if (checkboxEl) checkboxEl.disabled = true;
    try {
      const res = await apiPost("platform/toggle", payload, 30000);
      showToast(res?.message || `抖音私信已${enable ? "开启" : "关闭"}`, "success");
      await refreshAll(true);
    } catch (err) {
      if (checkboxEl) checkboxEl.checked = !enable;
      showToast(err.message || "切换抖音私信失败", "error");
    } finally {
      if (checkboxEl) checkboxEl.disabled = false;
    }
  }

  async function handleSelectProvider(providerId) {
    const sel = $("wiz-vision-provider-select");
    if (sel) sel.disabled = true;
    try {
      const patch = {
        understanding: { vision_provider_id: providerId },
      };
      const res = await apiPost("config", patch);
      if (res?.config) {
        applyQuickConfigResponse(patch, res.config, { refreshForm: true });
      } else {
        setNested(state.config, "understanding.vision_provider_id", providerId);
      }
      renderProviderCards();
      await refreshAll(true);
      const provDisplay = resolveProviderDisplayName(providerId);
      showWizardNotice(`已将看视频主大脑切换为「${provDisplay}」，立即生效。`, "ok");
      showToast(`已切换视频大脑为：${provDisplay}`, "success");
    } catch (err) {
      renderProviderCards();
      showToast(err.message || "切换视频大脑失败", "error");
    } finally {
      const nextSel = $("wiz-vision-provider-select");
      if (nextSel) nextSel.disabled = false;
    }
  }

  async function handleSelectFriend(platform, friendId, friendName) {
    if (platform !== "douyin") return;
    try {
      const name = String(friendName || friendId || "").trim();
      if (!name) return;
      state.selectedDyFriend = name;
      const existing = getNested(state.config, "douyin_dm.watched_conversations", []);
      const nextList = [name, ...(Array.isArray(existing) ? existing.filter((x) => x !== name) : [])];
      const patch = {
        proactive: { douyin_target_friend_name: name },
        douyin_dm: { watched_conversations: nextList },
      };

      const res = await apiPost("config", patch);
      if (res?.config) {
        applyQuickConfigResponse(patch, res.config, { refreshForm: true });
      }
      renderFriendPanels();
      await refreshAll(true);
      showToast(`已将「${name}」设为抖音私信好友`, "success");
    } catch (err) {
      showToast(err.message || "保存好友设置失败", "error");
    }
  }

  async function handleSaveWizardRoleGate() {
    const patch = {
      role_gate: {
        gate_mode: $("wiz-rg-mode").value,
        judge_provider_id: $("wiz-rg-provider").value,
      },
    };
    try {
      const res = await apiPost("config", patch);
      const wizRgProv = $("wiz-rg-provider");
      if (wizRgProv) wizRgProv.dataset.userEdited = "";
      if (res?.config) {
        applyQuickConfigResponse(patch, res.config, { refreshForm: true });
      }
      await refreshAll(true);
      showWizardNotice("角色状态门禁裁判设置已保存并生效。", "ok");
      showToast("角色状态门禁设置已保存", "success");
    } catch (err) {
      showToast(err.message || "保存门禁设置失败", "error");
    }
  }

  async function handleTestRoleGate(mode = "browse", customMount = null, customBtn = null) {
    const isComment = mode === "comment_reply";
    const btn = customBtn || (isComment ? $("btn-test-comment-gate") : $("btn-test-role-gate"));
    const loading = customMount ? null : $("rg-loading");
    const mount = customMount || $("rg-preview-mount");
    if (btn) {
      btn.disabled = true;
      btn.dataset.origLabel = btn.textContent;
      btn.textContent = "判断中…";
    }
    if (loading) loading.hidden = false;
    if (customMount) {
      customMount.hidden = false;
      const loadingTitle = isComment
        ? "正在读取角色此刻状态并评估是否适合回复 @ 互动…"
        : "正在读取角色此刻状态并请轻量裁判判断…";
      const loadingSub = isComment
        ? "纯只读预演，绝不会真实发送评论"
        : "纯只读预演，不会触发真实刷片，也不会发送任何聊天消息";
      customMount.innerHTML = `<div class="loading-box" style="margin-top:0"><span class="spinner" aria-hidden="true"></span><div><strong>${escapeHtml(loadingTitle)}</strong><p class="muted-text text-sm">${escapeHtml(loadingSub)}</p></div></div>`;
    }

    try {
      const payload = isComment ? { mode: "comment_reply", pending_count: 1 } : { mode: "browse" };
      const res = await apiPost("test/role-gate", payload, 35000);
      const decision = Object.assign({ mode }, res || {});
      const isWizardGate = customMount && customMount === $("wiz-gate-result");
      if (!customMount || isWizardGate) {
        state.roleGatePreview = decision;
        if (isWizardGate) {
          renderRoleGateCard(state.status?.role_gate || {});
          renderWizard();
          showWizardNotice(isComment ? "已完成此刻 @ 回复状态门禁只读试测！" : "已完成此刻刷视频状态门禁只读试测！", "ok");
        }
      }
      if (mount) {
        mount.hidden = false;
        mount.innerHTML = renderRoleGateDecisionHtml(decision, true);
      }
      showToast(isComment ? "已完成此刻 @ 回复状态判断预演" : "已完成此刻刷片状态判断预演", "success", 2200);
    } catch (err) {
      if (mount) {
        mount.hidden = false;
        mount.innerHTML = `<div class="alert-card alert-warning"><div class="alert-card-body"><strong>状态判断试测未完成</strong><p class="text-sm" style="margin-top:4px">${escapeHtml(err.message || "请检查陪伴插件或裁判模型配置后重试")}</p></div></div>`;
      }
      showToast(err.message || "状态判断试测失败", "error");
    } finally {
      if (loading) loading.hidden = true;
      if (btn) {
        btn.disabled = false;
        if (btn.dataset.origLabel) btn.textContent = btn.dataset.origLabel;
      }
    }
  }

  async function handleApplyPreset(presetId) {
    try {
      const res = await apiPost("preset", { preset: presetId });
      state.selectedPreset = presetId;
      if (res?.config) {
        applyQuickConfigResponse(null, res.config, { refreshForm: true });
      }
      syncWizardStep3FromConfig();
      const fb = $("preset-feedback");
      fb.textContent = res?.summary || "已套用该分享场景并自动保存。";
      fb.hidden = false;
      showWizardNotice(res?.summary || "已套用该分享场景（你已选好的视频大脑与模型分工保持不变）。", "ok");
      await refreshAll(true);
      showToast("分享场景已生效", "success");
    } catch (err) {
      showToast(err.message || "应用预设失败", "error");
    }
  }

  async function handleSaveWizardChannels() {
    const patch = {
      proactive: {
        bilibili_qq_share_mode: $("wiz-mode-bili-qq").value,
        qq_share_mode: $("wiz-mode-qq").value,
        douyin_share_mode: $("wiz-mode-douyin").value,
      },
    };
    try {
      const res = await apiPost("config", patch);
      state.selectedPreset = "";
      if (res?.config) {
        applyQuickConfigResponse(patch, res.config, { refreshForm: true });
      }
      syncWizardStep3FromConfig();
      await refreshAll(true);
      showWizardNotice("手动三通道分享策略已保存，现有方案已更新为自定义组合。", "ok");
      showToast("分享策略组合已保存", "success");
    } catch (err) {
      showToast(err.message || "保存分享组合失败", "error");
    }
  }

  async function runWatchRequest({ url, depth, mountEl, loadingEl, triggerBtn }) {
    const trimmed = String(url || "").trim();
    if (!trimmed) {
      showToast("请先粘贴一条抖音或哔哩哔哩视频链接", "warning");
      return;
    }

    if (triggerBtn) triggerBtn.disabled = true;
    if (loadingEl) loadingEl.hidden = false;
    if (mountEl) {
      mountEl.hidden = false;
      if (!loadingEl) {
        mountEl.innerHTML = `<div class="loading-box"><span class="spinner" aria-hidden="true"></span><div><strong>正在观看并分析视频…</strong><p class="muted-text text-sm">请稍候 5～25 秒</p></div></div>`;
      } else {
        mountEl.innerHTML = "";
      }
    }

    try {
      const data = await apiPost("test/watch", { url: trimmed, depth: depth || "standard" }, 150000);
      if (loadingEl) loadingEl.hidden = true;
      if (mountEl) {
        mountEl.hidden = false;
        mountEl.innerHTML = renderWatchResultHtml(data || {});
        if (mountEl === $("wiz-try-result")) {
          state.wizardVerified.watch = true;
          renderWizard();
          showWizardNotice("试看验收通过！画面与语音/字幕理解均运行顺畅。", "ok");
        }
      }
      showToast("已看懂这条视频！", "success");
      refreshAll(true);
      if (state.activeTab === "sandbox") loadHistory(true);
    } catch (err) {
      if (loadingEl) loadingEl.hidden = true;
      if (mountEl) {
        mountEl.hidden = false;
        mountEl.innerHTML = `<div class="alert-card alert-warning"><div class="alert-card-body"><strong>暂时未能看懂这条视频</strong><p class="text-sm" style="margin-top:4px">${escapeHtml(err.message || "请检查链接是否有效或稍后再试")}</p></div></div>`;
      }
      showToast(err.message || "试看失败", "error");
    } finally {
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  async function handleSelfTest() {
    const btn = $("btn-run-selftest");
    const panel = $("selftest-panel");
    const checksWrap = $("selftest-checks");
    const summaryEl = $("selftest-summary");

    btn.disabled = true;
    const orig = btn.textContent;
    btn.textContent = "自检进行中…";
    panel.hidden = false;
    summaryEl.textContent = "正在逐项检查双平台与视频大脑…";
    checksWrap.innerHTML = `<div class="muted-text text-sm">请稍候几秒…</div>`;

    try {
      const res = await apiPost("test/selftest", {}, 60000);
      summaryEl.textContent = res?.summary_text || "全链路自检完成";
      const checks = Array.isArray(res?.checks) ? res.checks : [];
      if (checks.length === 0) {
        checksWrap.innerHTML = `<div class="muted-text text-sm">暂无详细检查项</div>`;
      } else {
        checksWrap.innerHTML = checks.map((c) => {
          const ok = Boolean(c.ok);
          const lat = Number.isFinite(Number(c.latency_ms)) ? `${Math.round(Number(c.latency_ms))}ms` : "";
          return `
            <div class="selftest-item">
              <div class="selftest-item-left">
                <span class="check-mark ${ok ? "ok" : "fail"}">${ok ? "✓" : "!"}</span>
                <div>
                  <div class="selftest-name">${escapeHtml(c.name || "检查项")}</div>
                  <div class="selftest-detail">${escapeHtml(c.detail || (ok ? "正常" : "异常"))}</div>
                </div>
              </div>
              ${lat ? `<span class="latency-pill tabular">${escapeHtml(lat)}</span>` : ""}
            </div>
          `;
        }).join("");
      }
      showToast("自检完成", "success");
    } catch (err) {
      summaryEl.textContent = "自检未完成";
      checksWrap.innerHTML = `<div class="muted-text text-sm">${escapeHtml(err.message || "请稍后重试")}</div>`;
      showToast(err.message || "自检失败", "error");
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  }

  async function handleResetBreakers(key = "") {
    const breakerKey = typeof key === "string" ? key.trim() : "";
    try {
      const payload = breakerKey ? { key: breakerKey } : {};
      await apiPost("breaker/reset", payload);
      showToast(breakerKey === "browser_captcha" ? "已解除抖音安全冷却保护" : "已解除冷却保护状态", "success");
      await refreshAll(true);
    } catch (err) {
      showToast(err.message || "解除冷却失败", "error");
    }
  }

  async function handleSaveSettings(ev) {
    ev.preventDefault();
    const saveBtn = $("btn-settings-save");
    const fullPayload = collectSettingsPayload();
    const diffPayload = state.configSnapshot
      ? collectChangedSettingsPatch(fullPayload, state.configSnapshot)
      : fullPayload;
    if (Object.keys(diffPayload).length === 0) {
      setSettingsDirty(false);
      showToast("当前没有未保存的设置改动", "info", 2000);
      return;
    }
    saveBtn.disabled = true;
    const orig = saveBtn.textContent;
    saveBtn.textContent = "正在保存…";
    try {
      const res = await apiPost("config", diffPayload);
      if (res?.config) {
        state.config = normalizeConfigShape(res.config);
      } else {
        const merged = deepClone(state.config || {});
        for (const [sec, fields] of Object.entries(diffPayload)) {
          if (!fields || typeof fields !== "object") continue;
          for (const [k, v] of Object.entries(fields)) {
            setNested(merged, `${sec}.${k}`, v);
          }
        }
        state.config = normalizeConfigShape(merged);
      }
      state.configSnapshot = deepClone(state.config);
      const ciReplySel = $("ci-reply-provider");
      if (ciReplySel) delete ciReplySel.dataset.userEdited;
      populateSettingsForm(state.config);
      renderProviderCards();
      syncSelectedFriendsFromConfig();
      await refreshAll(true);
      loadCompanionTargets(false);
      showToast("设置已保存并立即生效", "success");
    } catch (err) {
      showToast(err.message || "保存设置失败，请重试", "error");
    } finally {
      saveBtn.disabled = false;
      saveBtn.textContent = orig;
    }
  }

  /* ========================================================================
     14. Event Binding & Boot
     ======================================================================== */

  /* ========================================================================
     15. Token Usage Analytics Dashboard (TAB 06)
     ======================================================================== */

  const USAGE_PALETTE = [
    "var(--usage-c1)",
    "var(--usage-c2)",
    "var(--usage-c3)",
    "var(--usage-c4)",
    "var(--usage-c5)",
    "var(--usage-c6)",
    "var(--usage-c7)",
    "var(--usage-c8)",
  ];

  const USAGE_PERIOD_LABELS = {
    today: "今日",
    "7d": "近 7 日",
    "30d": "近 30 日",
    all: "全部时间",
    date: "按指定日期",
  };

  const USAGE_CALL_KIND_LABELS = {
    vlm: "视觉理解",
    llm: "文本模型",
    decision: "决策模型",
    stt: "语音转写",
    embedding: "语义向量",
  };

  function formatUsageInt(val) {
    const n = Number(val);
    if (!Number.isFinite(n)) return "0";
    return Math.round(n).toLocaleString("zh-CN");
  }

  function formatUsageCompact(val) {
    const n = Number(val);
    if (!Number.isFinite(n) || n <= 0) return "0";
    if (n >= 100000000) return `${(n / 100000000).toFixed(2)}亿`;
    if (n >= 10000) return `${(n / 10000).toFixed(n >= 100000 ? 1 : 2)}万`;
    if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
    return String(Math.round(n));
  }

  function formatUsageRate(rate, fallback = "暂无回执") {
    if (rate === null || rate === undefined || rate === "") return fallback;
    const num = Number(rate);
    if (!Number.isFinite(num) || num < 0) return fallback;
    return `${num.toFixed(1)}%`;
  }

  function formatUsageLatency(ms) {
    const num = Number(ms);
    if (!Number.isFinite(num) || num <= 0) return "—";
    if (num >= 1000) return `${(num / 1000).toFixed(2)} 秒`;
    return `${Math.round(num)} ms`;
  }

  function formatUsageCallTime(ts) {
    if (ts === null || ts === undefined || ts === "") return "—";
    let d;
    if (typeof ts === "string" && Number.isNaN(Number(ts))) {
      d = new Date(ts);
    } else {
      const num = Number(ts);
      if (!Number.isFinite(num) || num <= 0) return "—";
      d = new Date(num > 1e12 ? num : num * 1000);
    }
    if (Number.isNaN(d.getTime())) return "—";
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    const hh = String(d.getHours()).padStart(2, "0");
    const mi = String(d.getMinutes()).padStart(2, "0");
    const ss = String(d.getSeconds()).padStart(2, "0");
    return `${mm}-${dd} ${hh}:${mi}:${ss}`;
  }

  function labelUsageSource(src) {
    const key = String(src || "").toLowerCase();
    if (key === "reported") return { text: "已确认", cls: "pill-success" };
    if (key === "non_token") return { text: "辅助调用", cls: "pill-info" };
    if (key === "unconfirmed") return { text: "未确认", cls: "pill-warning" };
    return { text: "已记录", cls: "pill-neutral" };
  }

  function labelUsageKind(kind) {
    return USAGE_CALL_KIND_LABELS[String(kind || "").toLowerCase()] || "模型调用";
  }

  function usageSceneFriendlyLabel(sceneKey, explicitLabel) {
    if (explicitLabel && String(explicitLabel).trim()) return String(explicitLabel).trim();
    const map = {
      video_understand_native: "原生视频理解",
      video_understand_long: "长视频独立理解",
      video_understand_keyframes: "关键帧与字幕理解",
      video_understand_fallback: "封面与简介兜底",
      note_understand: "图文笔记理解",
      video_rewatch: "视频片段复看",
      taste_refine: "看片口味精评",
      role_gate_llm: "角色状态门禁",
      proactive_rerank: "自主刷片重排",
      proactive_share: "主动分享文案",
      comment_at_owner: "评论区 @ 主人",
      bili_comment_reply: "B站评论区回复",
      douyin_comment_reply: "抖音评论区回复",
      interest_profile_draft: "兴趣画像草稿",
      topic_digest: "跨视频主题汇总",
      decision_role_gate: "决策模型·角色门禁",
      decision_triage: "决策模型·候选初筛",
      decision_taste: "决策模型·口味评分",
      decision_comment_gate: "决策模型·评论门禁",
      decision_memory_recall: "决策模型·记忆召回",
      decision_digest_refresh: "决策模型·摘要复新",
      stt_transcribe: "语音转写",
      embedding_search: "语义向量检索",
    };
    return map[String(sceneKey || "")] || String(sceneKey || "未知场景");
  }

  function sanitizeUsageMetaPreview(meta) {
    if (!meta || typeof meta !== "object") return "";
    const parts = [];
    for (const [k, v] of Object.entries(meta)) {
      const kl = String(k || "").toLowerCase();
      if (!kl || kl.includes("cookie") || kl.includes("secret") || kl.includes("token") || kl.includes("prompt") || kl.includes("key")) {
        continue;
      }
      if (v === null || v === undefined || v === "") continue;
      if (typeof v === "object") continue;
      parts.push(`${k}: ${String(v)}`);
      if (parts.length >= 4) break;
    }
    return parts.join(" · ");
  }

  function todayLocalIsoDate() {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }

  async function loadTokenUsage(silent = false) {
    const seq = ++state.usage.requestSeq;
    state.usage.loading = true;
    const loadBox = $("usage-loading-box");
    const refreshBtn = $("btn-usage-refresh");
    if (loadBox && !state.usage.loaded) loadBox.hidden = false;
    if (refreshBtn) {
      refreshBtn.disabled = true;
      refreshBtn.textContent = "刷新中…";
    }

    const params = {
      period: state.usage.period || "7d",
      limit: 80,
    };
    if (state.usage.date) params.date = state.usage.date;
    if (state.usage.hour) params.hour = state.usage.hour;
    if (state.usage.scene) params.scene = state.usage.scene;
    if (state.usage.model) params.model = state.usage.model;
    if (state.usage.status && state.usage.status !== "all") params.status = state.usage.status;
    if (state.usage.q && state.usage.q.trim()) params.q = state.usage.q.trim();

    try {
      const data = await apiGet("token-usage", params, 20000);
      if (seq !== state.usage.requestSeq) return;
      state.usage.data = data && typeof data === "object" ? data : {};
      state.usage.loaded = true;
      renderTokenUsage();
      if (!silent) showToast("用量统计已刷新", "success", 1800);
    } catch (err) {
      if (seq !== state.usage.requestSeq) return;
      showToast(extractErrorMessage(err, "加载 Token 用量统计失败，请稍后重试"), "error");
    } finally {
      if (seq === state.usage.requestSeq) {
        state.usage.loading = false;
        if (loadBox) loadBox.hidden = true;
        if (refreshBtn) {
          refreshBtn.disabled = false;
          refreshBtn.textContent = "刷新";
        }
      }
    }
  }

  function syncUsageControlsUi(data) {
    const period = state.usage.period || "7d";
    const tabs = $("usage-period-tabs");
    if (tabs) {
      tabs.querySelectorAll("[data-usage-period]").forEach((btn) => {
        const active = btn.dataset.usagePeriod === period;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
    }
    const dateWrap = $("usage-date-wrap");
    const datePicker = $("usage-date-picker");
    if (dateWrap) dateWrap.hidden = period !== "date";
    if (datePicker && period === "date") {
      datePicker.value = state.usage.date || String(data?.selected_date || todayLocalIsoDate());
    }
    const periodBadge = $("usage-period-badge");
    if (periodBadge) {
      periodBadge.textContent = period === "date"
        ? `指定日期 ${state.usage.date || data?.selected_date || ""}`.trim()
        : (USAGE_PERIOD_LABELS[period] || "近 7 日");
    }
    const tzPill = $("usage-tz-pill");
    if (tzPill) {
      tzPill.textContent = String(data?.timezone || "本地时区");
    }
    const updatedEl = $("usage-updated-hint");
    if (updatedEl) {
      updatedEl.textContent = data?.generated_at
        ? `更新于 ${formatUsageCallTime(data.generated_at)}`
        : "已同步";
    }
  }

  function renderUsageDrillBar(data) {
    const bar = $("usage-drill-bar");
    const chipsEl = $("usage-drill-chips");
    if (!bar || !chipsEl) return;
    const chips = [];
    if (state.usage.period === "date" && state.usage.date) {
      chips.push({ field: "date", label: `日期：${state.usage.date}` });
    }
    if (state.usage.hour) {
      chips.push({ field: "hour", label: `时段：${state.usage.hour}` });
    }
    if (state.usage.scene) {
      const found = (data?.filters?.scenes || []).find((s) => s.key === state.usage.scene);
      chips.push({ field: "scene", label: `场景：${usageSceneFriendlyLabel(state.usage.scene, found?.label)}` });
    }
    if (state.usage.model) {
      chips.push({ field: "model", label: `模型：${state.usage.model}` });
    }
    if (state.usage.status && state.usage.status !== "all") {
      const stLabels = { ok: "仅成功", error: "仅失败", unconfirmed: "用量未确认", low_cache: "低缓存命中" };
      chips.push({ field: "status", label: `状态：${stLabels[state.usage.status] || state.usage.status}` });
    }
    if (state.usage.q && state.usage.q.trim()) {
      chips.push({ field: "q", label: `搜索：${state.usage.q.trim()}` });
    }
    if (chips.length === 0) {
      bar.hidden = true;
      chipsEl.innerHTML = "";
      return;
    }
    bar.hidden = false;
    chipsEl.innerHTML = chips.map((c) => (
      `<button type="button" class="usage-drill-chip" data-usage-clear-field="${escapeHtml(c.field)}" title="点击移除该筛选项">${escapeHtml(c.label)} <span aria-hidden="true">×</span></button>`
    )).join("");
  }

  function renderUsageHeroAndKpis(data) {
    const s = data?.summary || {};
    const comp = data?.comparison || {};
    const budget = data?.budget || {};

    const totalTokens = Number(s.total_tokens || 0);
    const inputTokens = Number(s.input_tokens || 0);
    const cachedInput = Number(s.cached_input_tokens || 0);
    const uncachedInput = s.uncached_input_tokens !== undefined
      ? Number(s.uncached_input_tokens || 0)
      : Math.max(0, inputTokens - cachedInput);
    const cacheWrite = Number(s.cache_write_tokens || 0);
    const outputTokens = Number(s.output_tokens || 0);
    const reasoningTokens = Number(s.reasoning_tokens || 0);
    const normalOutput = Math.max(0, outputTokens - reasoningTokens);

    const totalCalls = Number(s.total_calls || 0);
    const okCalls = Number(s.ok_calls || 0);
    const errorCalls = Number(s.error_calls || 0);
    const reportedCalls = Number(s.reported_calls || 0);
    const unconfirmedCalls = Number(s.unconfirmed_calls || 0);
    const nonTokenCalls = Number(s.non_token_calls || 0);

    const heroTotalEl = $("usage-hero-total");
    if (heroTotalEl) heroTotalEl.textContent = formatUsageInt(totalTokens);

    const deltaEl = $("usage-hero-delta");
    if (deltaEl) {
      const compLabel = String(comp.label || "").trim();
      const hasPct = comp.delta_pct !== null && comp.delta_pct !== undefined && Number.isFinite(Number(comp.delta_pct));
      if (compLabel && hasPct) {
        const pct = Number(comp.delta_pct);
        const sign = pct > 0 ? "+" : "";
        deltaEl.textContent = `${compLabel} ${sign}${pct.toFixed(1)}%`;
        deltaEl.className = `usage-delta-badge ${pct > 0.5 ? "is-up" : (pct < -0.5 ? "is-down" : "is-flat")}`;
        deltaEl.hidden = false;
      } else if (compLabel && Number(comp.prev_total_tokens || 0) === 0 && totalTokens > 0) {
        deltaEl.textContent = `${compLabel} 新增消耗`;
        deltaEl.className = "usage-delta-badge is-up";
        deltaEl.hidden = false;
      } else {
        deltaEl.hidden = true;
      }
    }

    const pillsEl = $("usage-hero-pills");
    if (pillsEl) {
      const pills = [
        `<span class="mini-badge">总调用 ${formatUsageInt(totalCalls)} 次</span>`,
        `<span class="mini-badge is-running">已确认 ${formatUsageInt(reportedCalls)} 次</span>`,
      ];
      if (unconfirmedCalls > 0) {
        pills.push(`<span class="mini-badge is-warn">未确认 ${formatUsageInt(unconfirmedCalls)} 次</span>`);
      }
      if (nonTokenCalls > 0) {
        pills.push(`<span class="mini-badge">辅助调用 ${formatUsageInt(nonTokenCalls)} 次</span>`);
      }
      if (errorCalls > 0) {
        pills.push(`<span class="mini-badge is-danger">失败 ${formatUsageInt(errorCalls)} 次</span>`);
      }
      pillsEl.innerHTML = pills.join("");
    }

    // Proportional Token Split Ribbon
    const ribbonEl = $("usage-split-ribbon");
    const splitCap = $("usage-split-caption");
    const splitSum = cachedInput + uncachedInput + normalOutput + reasoningTokens;
    if (ribbonEl) {
      if (splitSum <= 0) {
        ribbonEl.innerHTML = "";
      } else {
        const segs = [
          { cls: "is-cache", label: "缓存命中", val: cachedInput },
          { cls: "is-input", label: "其余输入", val: uncachedInput },
          { cls: "is-output", label: "常规输出", val: normalOutput },
          { cls: "is-reason", label: "思考 Token", val: reasoningTokens },
        ].filter((seg) => seg.val > 0);
        ribbonEl.innerHTML = segs.map((seg) => {
          const pct = (seg.val / splitSum) * 100;
          return `<div class="usage-split-seg ${seg.cls}" style="width:${pct.toFixed(2)}%" title="${escapeHtml(seg.label)}：${escapeHtml(formatUsageInt(seg.val))}（${pct.toFixed(1)}%）"></div>`;
        }).join("");
      }
    }
    if (splitCap) {
      splitCap.textContent = splitSum > 0
        ? `输入 ${((inputTokens / splitSum) * 100).toFixed(1)}% · 输出 ${((outputTokens / splitSum) * 100).toFixed(1)}%`
        : "暂无已确认 Token 构成";
    }
    const setText = (id, val) => { const el = $(id); if (el) el.textContent = val; };
    setText("usage-leg-cache", formatUsageInt(cachedInput));
    setText("usage-leg-input", formatUsageInt(uncachedInput));
    setText("usage-leg-output", formatUsageInt(normalOutput));
    setText("usage-leg-reason", formatUsageInt(reasoningTokens));

    // Today's Budget Watermark Bar
    const todayTok = Number(budget.today_tokens || 0);
    const softCap = Number(budget.soft_cap ?? -1);
    const hardCap = Number(budget.hard_cap ?? -1);
    const budgetTextEl = $("usage-budget-text");
    const budgetBar = $("usage-budget-bar");
    const softMark = $("usage-budget-soft-mark");
    const hasSoft = Number.isFinite(softCap) && softCap > 0;
    const hasHard = Number.isFinite(hardCap) && hardCap > 0;
    if (budgetTextEl && budgetBar) {
      if (!hasSoft && !hasHard) {
        budgetTextEl.textContent = `今日已用 ${formatUsageInt(todayTok)} · 未设上限`;
        budgetBar.style.width = todayTok > 0 ? "18%" : "0%";
        budgetBar.className = "usage-budget-bar";
        if (softMark) softMark.hidden = true;
      } else {
        const denom = hasHard ? hardCap : softCap;
        const pct = Math.max(0, Math.min(100, (todayTok / Math.max(1, denom)) * 100));
        const capParts = [];
        if (hasSoft) capParts.push(`软上限 ${formatUsageInt(softCap)}`);
        if (hasHard) capParts.push(`硬上限 ${formatUsageInt(hardCap)}`);
        budgetTextEl.textContent = `今日已用 ${formatUsageInt(todayTok)} / ${capParts.join(" · ")}（${pct.toFixed(0)}%）`;
        budgetBar.style.width = `${pct.toFixed(1)}%`;
        const tone = (hasHard && todayTok >= hardCap)
          ? "is-danger"
          : ((hasSoft && todayTok >= softCap) ? "is-warn" : "");
        budgetBar.className = `usage-budget-bar ${tone}`.trim();
        if (softMark) {
          if (hasSoft && hasHard && softCap < hardCap) {
            softMark.style.left = `${((softCap / hardCap) * 100).toFixed(1)}%`;
            softMark.hidden = false;
          } else {
            softMark.hidden = true;
          }
        }
      }
    }

    // 4 Core KPI cards
    setText("usage-kpi-input", formatUsageInt(inputTokens));
    const cacheRateStr = formatUsageRate(s.cache_hit_rate, "暂无回执");
    setText(
      "usage-kpi-cache",
      s.cache_hit_rate !== null && s.cache_hit_rate !== undefined
        ? `缓存命中率：${cacheRateStr}（命中 ${formatUsageInt(cachedInput)}）`
        : "缓存命中率：暂无回执"
    );

    setText("usage-kpi-output", formatUsageInt(outputTokens));
    setText(
      "usage-kpi-reasoning",
      reasoningTokens > 0
        ? `含思考 Token：${formatUsageInt(reasoningTokens)}（占输出 ${outputTokens > 0 ? ((reasoningTokens / outputTokens) * 100).toFixed(1) : "0.0"}%）`
        : "含思考 Token：0"
    );

    const succRate = totalCalls > 0 ? `${((okCalls / totalCalls) * 100).toFixed(1)}%` : "—";
    setText("usage-kpi-success", succRate);
    const confRateStr = formatUsageRate(s.confirmed_rate, "—");
    setText("usage-kpi-confirmed", `回执确认率：${confRateStr} · 失败 ${formatUsageInt(errorCalls)} 次`);

    setText("usage-kpi-avg-tokens", reportedCalls > 0 ? `${formatUsageInt(s.avg_tokens_per_call || 0)} / 次` : "—");
    setText("usage-kpi-latency", `平均耗时：${formatUsageLatency(s.avg_latency_ms)}`);

    // Collapsible 8-cell more metrics
    const moreGrid = $("usage-more-grid");
    if (moreGrid) {
      const cells = [
        { label: "缓存命中 Token", val: formatUsageInt(cachedInput) },
        { label: "缓存写入 Token", val: formatUsageInt(cacheWrite) },
        { label: "未缓存输入", val: formatUsageInt(uncachedInput) },
        { label: "缓存分母输入", val: Number(s.cache_input_tokens || 0) > 0 ? formatUsageInt(s.cache_input_tokens) : "暂无回执" },
        { label: "已确认调用", val: `${formatUsageInt(reportedCalls)} 次` },
        { label: "未确认调用", val: `${formatUsageInt(unconfirmedCalls)} 次` },
        { label: "辅助调用（非计费）", val: `${formatUsageInt(nonTokenCalls)} 次` },
        {
          label: comp.label ? `${comp.label}基准` : "上周期总量",
          val: comp.prev_total_tokens !== undefined ? formatUsageInt(comp.prev_total_tokens) : "—",
        },
      ];
      moreGrid.innerHTML = cells.map((c) => (
        `<div class="usage-more-cell"><span class="usage-more-label">${escapeHtml(c.label)}</span><span class="usage-more-val tabular">${escapeHtml(c.val)}</span></div>`
      )).join("");
    }
  }

  function renderUsageEmptyState(title, desc) {
    const show7d = state.usage.period !== "7d";
    const showAll = state.usage.period !== "all";
    return `
      <div class="usage-empty-box">
        <strong>${escapeHtml(title)}</strong>
        <p>${escapeHtml(desc)}</p>
        <div class="usage-empty-actions">
          ${show7d ? '<button type="button" class="btn btn-secondary btn-xs" data-usage-quick-period="7d">查看近 7 日</button>' : ""}
          ${showAll ? '<button type="button" class="btn btn-ghost btn-xs" data-usage-quick-period="all">查看全部记录</button>' : ""}
        </div>
      </div>
    `;
  }

  function renderUsageTrend(data) {
    const mode = state.usage.trendMode === "hourly" ? "hourly" : "daily";
    const modeTabs = $("usage-trend-mode-tabs");
    if (modeTabs) {
      modeTabs.querySelectorAll("[data-usage-trend]").forEach((btn) => {
        const active = btn.dataset.usageTrend === mode;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
    }
    const subEl = $("usage-trend-sub");
    const lineLeg = $("usage-trend-line-leg");
    if (subEl) {
      subEl.textContent = mode === "hourly"
        ? "按小时展示消耗分布，点击任意柱条可下钻查看该时段明细"
        : "堆叠柱展示缓存 / 输入 / 输出构成，折线标示总量走势，点击柱条可按日下钻";
    }
    if (lineLeg) lineLeg.hidden = mode === "hourly";

    const mount = $("usage-trend-chart");
    if (!mount) return;
    const rows = mode === "hourly"
      ? (Array.isArray(data?.hourly) ? data.hourly : [])
      : (Array.isArray(data?.daily) ? data.daily : []);

    const hasAnyValue = rows.some((r) => Number(r.total_tokens || 0) > 0 || Number(r.total_calls || 0) > 0);
    if (rows.length === 0 || !hasAnyValue) {
      mount.innerHTML = renderUsageEmptyState(
        mode === "hourly" ? "当前时间窗暂无小时分布记录" : "当前时间窗暂无模型消耗记录",
        "发送视频链接看片、启用角色状态门禁或评论互动后，真实模型消耗会自动记录在这里。"
      );
      return;
    }

    const maxTok = Math.max(1, ...rows.map((r) => Number(r.total_tokens || 0)));
    const BAR_MAX_PCT = 88;
    const SVG_H = 158;
    let svgMarkup = "";
    if (mode === "daily" && rows.length >= 1) {
      const n = rows.length;
      const pts = rows.map((r, idx) => {
        const x = n === 1 ? 500 : ((idx + 0.5) / n) * 1000;
        const totPct = (Number(r.total_tokens || 0) / maxTok) * BAR_MAX_PCT;
        const y = SVG_H * (1 - totPct / 100);
        return { x: Number(x.toFixed(1)), y: Number(Math.max(4, Math.min(SVG_H, y)).toFixed(1)) };
      });
      const polyPoints = pts.map((p) => `${p.x},${p.y}`).join(" ");
      const topGridY = Number((SVG_H * (1 - BAR_MAX_PCT / 100)).toFixed(1));
      const midGridY = Number((SVG_H * (1 - BAR_MAX_PCT / 200)).toFixed(1));
      svgMarkup = `
        <svg class="usage-trend-svg" viewBox="0 0 1000 ${SVG_H}" preserveAspectRatio="none" aria-hidden="true">
          <line class="usage-svg-grid" vector-effect="non-scaling-stroke" x1="0" y1="${topGridY}" x2="1000" y2="${topGridY}"></line>
          <line class="usage-svg-grid" vector-effect="non-scaling-stroke" x1="0" y1="${midGridY}" x2="1000" y2="${midGridY}"></line>
          <line class="usage-svg-grid" vector-effect="non-scaling-stroke" x1="0" y1="${SVG_H}" x2="1000" y2="${SVG_H}"></line>
          ${pts.length > 1 ? `<polyline class="usage-svg-line" vector-effect="non-scaling-stroke" points="${polyPoints}"></polyline>` : ""}
        </svg>
      `;
    }

    const barsHtml = rows.map((r) => {
      const tot = Number(r.total_tokens || 0);
      const cached = Number(r.cached_input_tokens || 0);
      const inp = Number(r.input_tokens || 0);
      const uncached = r.uncached_input_tokens !== undefined
        ? Number(r.uncached_input_tokens || 0)
        : Math.max(0, inp - cached);
      const out = Number(r.output_tokens || 0);
      const hOut = Math.max(0, (out / maxTok) * BAR_MAX_PCT);
      const hIn = Math.max(0, (uncached / maxTok) * BAR_MAX_PCT);
      const hCache = Math.max(0, (cached / maxTok) * BAR_MAX_PCT);
      const totPct = Math.max(0, Math.min(BAR_MAX_PCT, (tot / maxTok) * BAR_MAX_PCT));

      const isHour = mode === "hourly";
      const keyAttr = isHour
        ? `data-usage-hour="${escapeHtml(r.hour_key || r.label || "")}"`
        : `data-usage-day="${escapeHtml(r.day || "")}"`;
      const selected = isHour
        ? (Boolean(state.usage.hour) && state.usage.hour === String(r.hour_key || ""))
        : (state.usage.period === "date" && state.usage.date === String(r.day || ""));
      const lbl = String(r.label || (isHour ? r.hour_key : r.day) || "");
      const tip = `${lbl}｜总量 ${formatUsageInt(tot)} Token（缓存 ${formatUsageInt(cached)} / 输入 ${formatUsageInt(uncached)} / 输出 ${formatUsageInt(out)}）｜共 ${formatUsageInt(r.total_calls || 0)} 次调用`;
      return `
        <button type="button" class="usage-bar-col${selected ? " is-selected" : ""}" ${keyAttr} title="${escapeHtml(tip)}">
          <span class="usage-bar-stack-wrap">
            <span class="usage-bar-stack-box">
              ${hOut > 0 ? `<span class="usage-bar-seg is-output" style="height:${hOut.toFixed(1)}%"></span>` : ""}
              ${hIn > 0 ? `<span class="usage-bar-seg is-input" style="height:${hIn.toFixed(1)}%"></span>` : ""}
              ${hCache > 0 ? `<span class="usage-bar-seg is-cache" style="height:${hCache.toFixed(1)}%"></span>` : ""}
            </span>
            ${!isHour ? `<span class="usage-bar-dot" style="bottom:${totPct.toFixed(2)}%" aria-hidden="true"></span>` : ""}
          </span>
          <span class="usage-bar-label tabular">${escapeHtml(lbl)}</span>
        </button>
      `;
    }).join("");

    mount.innerHTML = `
      <div class="usage-bars-wrap">
        ${svgMarkup}
        <div class="usage-bars-grid">${barsHtml}</div>
      </div>
    `;
  }

  function renderUsageComposition(data) {
    const mode = state.usage.compMode === "model" ? "model" : "scene";
    const modeTabs = $("usage-comp-mode-tabs");
    if (modeTabs) {
      modeTabs.querySelectorAll("[data-usage-comp]").forEach((btn) => {
        const active = btn.dataset.usageComp === mode;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
    }
    const mount = $("usage-comp-chart");
    if (!mount) return;

    const rawList = mode === "model"
      ? (Array.isArray(data?.by_model) ? data.by_model : [])
      : (Array.isArray(data?.by_scene) ? data.by_scene : []);

    if (rawList.length === 0) {
      mount.innerHTML = renderUsageEmptyState(
        mode === "model" ? "暂无按模型渠道的消耗排行" : "暂无按功能场景的消耗排行",
        "产生模型调用后将在此自动汇总 Top 8 占比排行。"
      );
      return;
    }

    const sorted = [...rawList].sort((a, b) => (
      Number(b.total_tokens || 0) - Number(a.total_tokens || 0)
      || Number(b.total_calls || 0) - Number(a.total_calls || 0)
    ));
    const topItems = sorted.slice(0, 8);
    const sumTokens = sorted.reduce((acc, it) => acc + Number(it.total_tokens || 0), 0);
    const sumCalls = sorted.reduce((acc, it) => acc + Number(it.total_calls || 0), 0);
    const useCallsMetric = sumTokens <= 0;
    const denom = Math.max(1, useCallsMetric ? sumCalls : sumTokens);

    const gradStops = [];
    let accPct = 0;
    topItems.forEach((it, idx) => {
      const val = useCallsMetric ? Number(it.total_calls || 0) : Number(it.total_tokens || 0);
      const pct = (val / denom) * 100;
      if (pct <= 0) return;
      const color = USAGE_PALETTE[idx % USAGE_PALETTE.length];
      gradStops.push(`${color} ${accPct.toFixed(2)}% ${(accPct + pct).toFixed(2)}%`);
      accPct += pct;
    });
    if (accPct < 100) {
      gradStops.push(`var(--surface-sunken) ${accPct.toFixed(2)}% 100%`);
    }
    const donutStyle = gradStops.length > 0
      ? `background: conic-gradient(${gradStops.join(", ")});`
      : "background: var(--surface-sunken);";

    const maxItemVal = Math.max(1, ...topItems.map((it) => (useCallsMetric ? Number(it.total_calls || 0) : Number(it.total_tokens || 0))));
    const rankRows = topItems.map((it, idx) => {
      const color = USAGE_PALETTE[idx % USAGE_PALETTE.length];
      const keyVal = mode === "model" ? String(it.model_key || "未命名模型") : String(it.scene || "");
      const displayName = mode === "model"
        ? keyVal
        : usageSceneFriendlyLabel(it.scene, it.label);
      const tok = Number(it.total_tokens || 0);
      const calls = Number(it.total_calls || 0);
      const share = it.share_pct !== undefined && !useCallsMetric
        ? Number(it.share_pct)
        : ((useCallsMetric ? calls : tok) / denom) * 100;
      const fillPct = Math.max(4, ((useCallsMetric ? calls : tok) / maxItemVal) * 100);
      const selected = mode === "model"
        ? (state.usage.model === keyVal)
        : (state.usage.scene === keyVal);
      const dataAttr = mode === "model"
        ? `data-usage-model="${escapeHtml(keyVal)}"`
        : `data-usage-scene="${escapeHtml(keyVal)}"`;
      const metricText = tok > 0
        ? `${formatUsageInt(tok)} (${share.toFixed(1)}%) · ${formatUsageInt(calls)} 次`
        : `辅助 ${formatUsageInt(calls)} 次`;
      return `
        <button type="button" class="usage-rank-row${selected ? " is-selected" : ""}" ${dataAttr} title="点击筛选「${escapeHtml(displayName)}」的调用明细">
          <div class="usage-rank-top">
            <span class="usage-rank-name"><i class="usage-dot" style="background:${color}"></i><span>${escapeHtml(displayName)}</span></span>
            <span class="usage-rank-val tabular">${escapeHtml(metricText)}</span>
          </div>
          <div class="usage-rank-track"><div class="usage-rank-fill" style="width:${fillPct.toFixed(1)}%;background:${color}"></div></div>
        </button>
      `;
    }).join("");

    mount.innerHTML = `
      <div class="usage-comp-layout">
        <div class="usage-donut-wrap">
          <div class="usage-donut" style="${donutStyle}">
            <div class="usage-donut-hole">
              <span class="usage-donut-total tabular">${escapeHtml(useCallsMetric ? `${formatUsageInt(sumCalls)} 次` : formatUsageCompact(sumTokens))}</span>
              <span class="usage-donut-sub">${escapeHtml(useCallsMetric ? "辅助调用" : "总 Token")}</span>
            </div>
          </div>
        </div>
        <div class="usage-rank-list">${rankRows}</div>
      </div>
    `;
  }

  function syncUsageFilterDropdowns(data) {
    const sceneSel = $("usage-filter-scene");
    if (sceneSel) {
      const scenes = Array.isArray(data?.filters?.scenes) ? data.filters.scenes : [];
      const cur = state.usage.scene || "";
      const opts = ['<option value="">全部功能场景</option>'];
      const seen = new Set();
      for (const s of scenes) {
        const k = String(s?.key || "").trim();
        if (!k || seen.has(k)) continue;
        seen.add(k);
        opts.push(`<option value="${escapeHtml(k)}">${escapeHtml(usageSceneFriendlyLabel(k, s.label))}</option>`);
      }
      if (cur && !seen.has(cur)) {
        opts.push(`<option value="${escapeHtml(cur)}">${escapeHtml(usageSceneFriendlyLabel(cur, ""))}</option>`);
      }
      sceneSel.innerHTML = opts.join("");
      sceneSel.value = cur;
    }

    const modelSel = $("usage-filter-model");
    if (modelSel) {
      const models = Array.isArray(data?.filters?.models) ? data.filters.models : [];
      const cur = state.usage.model || "";
      const opts = ['<option value="">全部模型渠道</option>'];
      const seen = new Set();
      for (const m of models) {
        const k = String(m || "").trim();
        if (!k || seen.has(k)) continue;
        seen.add(k);
        opts.push(`<option value="${escapeHtml(k)}">${escapeHtml(k)}</option>`);
      }
      if (cur && !seen.has(cur)) {
        opts.push(`<option value="${escapeHtml(cur)}">${escapeHtml(cur)}</option>`);
      }
      modelSel.innerHTML = opts.join("");
      modelSel.value = cur;
    }

    const statusSel = $("usage-filter-status");
    if (statusSel) statusSel.value = state.usage.status || "all";
    const searchEl = $("usage-search-input");
    if (searchEl && searchEl.value !== state.usage.q) searchEl.value = state.usage.q || "";
  }

  function renderUsageDetails(data) {
    const activeTab = state.usage.detailTab || "recent";
    const tabsWrap = $("usage-detail-tabs");
    if (tabsWrap) {
      tabsWrap.querySelectorAll("[data-usage-detail]").forEach((btn) => {
        const active = btn.dataset.usageDetail === activeTab;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
    }
    const filtersBar = $("usage-recent-filters");
    if (filtersBar) filtersBar.hidden = activeTab !== "recent";

    const panes = ["recent", "scene", "model", "daily"];
    for (const p of panes) {
      const el = $(`usage-detail-${p}`);
      if (el) el.hidden = p !== activeTab;
    }

    const recent = Array.isArray(data?.recent) ? data.recent : [];
    const byScene = Array.isArray(data?.by_scene) ? data.by_scene : [];
    const byModel = Array.isArray(data?.by_model) ? data.by_model : [];
    const daily = Array.isArray(data?.daily) ? data.daily : [];

    const countEl = $("usage-detail-count");
    if (countEl) {
      const cnt = activeTab === "recent" ? recent.length
        : (activeTab === "scene" ? byScene.length
          : (activeTab === "model" ? byModel.length : daily.length));
      countEl.textContent = `共 ${formatUsageInt(cnt)} 条记录`;
    }

    // 1. Recent calls expandable list
    const recentPane = $("usage-detail-recent");
    if (recentPane) {
      if (recent.length === 0) {
        recentPane.innerHTML = renderUsageEmptyState(
          "当前筛选条件下暂无调用明细",
          "可以尝试清除上方钻取条件，或切换到近 7 日 / 全部时间查看历史调用。"
        );
      } else {
        recentPane.innerHTML = `<div class="usage-call-list">${recent.map((r) => {
          const isErr = String(r.status || "ok").toLowerCase() !== "ok";
          const srcBadge = isErr
            ? { text: "失败", cls: "pill-danger" }
            : labelUsageSource(r.usage_source);
          const sceneName = usageSceneFriendlyLabel(r.scene, r.scene_label);
          const modelStr = String(r.model_key || r.model_name || "默认模型");
          const totVal = Number(r.total_tokens || 0);
          const tokBadge = r.usage_source === "non_token"
            ? labelUsageKind(r.call_kind)
            : (r.usage_source === "unconfirmed" ? "用量未确认" : `${formatUsageInt(totVal)} Token`);
          const cacheStr = r.cache_reported
            ? `${formatUsageInt(r.cached_input_tokens || 0)}（${formatUsageRate(r.cache_hit_rate, "—")}）`
            : "暂无回执";
          const platStr = r.platform ? labelPlatform(r.platform) : "通用";
          const metaNote = sanitizeUsageMetaPreview(r.meta);
          return `
            <details class="usage-call-row">
              <summary class="usage-call-summary">
                <div class="usage-call-main">
                  <span class="usage-call-time tabular">${escapeHtml(formatUsageCallTime(r.created_at))}</span>
                  <span class="usage-call-scene">${escapeHtml(sceneName)}</span>
                  <span class="mini-badge">${escapeHtml(labelUsageKind(r.call_kind))}</span>
                  <span class="usage-call-model" title="${escapeHtml(modelStr)}">${escapeHtml(modelStr)}</span>
                </div>
                <div class="usage-call-stats">
                  <span class="status-pill ${srcBadge.cls}">${escapeHtml(srcBadge.text)}</span>
                  <span class="usage-call-tokens tabular">${escapeHtml(tokBadge)}</span>
                  <span class="muted-text text-xs tabular">${escapeHtml(formatUsageLatency(r.latency_ms))}</span>
                </div>
              </summary>
              <div class="usage-call-body">
                <div class="usage-call-kv"><span>输入 Token</span><strong class="tabular">${escapeHtml(r.usage_source === "reported" ? formatUsageInt(r.input_tokens || 0) : "—")}</strong></div>
                <div class="usage-call-kv"><span>缓存命中</span><strong class="tabular">${escapeHtml(cacheStr)}</strong></div>
                <div class="usage-call-kv"><span>输出 / 思考</span><strong class="tabular">${escapeHtml(r.usage_source === "reported" ? `${formatUsageInt(r.output_tokens || 0)}（思考 ${formatUsageInt(r.reasoning_tokens || 0)}）` : "—")}</strong></div>
                <div class="usage-call-kv"><span>缓存写入</span><strong class="tabular">${escapeHtml(Number(r.cache_write_tokens || 0) > 0 ? formatUsageInt(r.cache_write_tokens) : "0")}</strong></div>
                <div class="usage-call-kv"><span>所属平台</span><strong>${escapeHtml(platStr)}</strong></div>
                <div class="usage-call-kv"><span>耗时与状态</span><strong>${escapeHtml(formatUsageLatency(r.latency_ms))} · ${escapeHtml(isErr ? `异常(${r.error_type || "未知错误"})` : "正常")}</strong></div>
                <div class="usage-call-kv"><span>关联条目</span><strong>${escapeHtml(r.media_key || "—")}</strong></div>
                <div class="usage-call-kv"><span>附注信息</span><strong>${escapeHtml(metaNote || (r.hour_local || r.day_local || "—"))}</strong></div>
              </div>
            </details>
          `;
        }).join("")}</div>`;
      }
    }

    // 2. Scene table
    const scenePane = $("usage-detail-scene");
    if (scenePane) {
      if (byScene.length === 0) {
        scenePane.innerHTML = renderUsageEmptyState("暂无场景明细数据", "切换时间窗口或触发模型调用后将在此展示分场景统计。");
      } else {
        scenePane.innerHTML = `
          <div class="usage-table-wrap">
            <table class="usage-table">
              <thead><tr><th>功能场景</th><th>类型</th><th class="num">调用次数</th><th class="num">总 Token</th><th class="num">输入 / 缓存命中</th><th class="num">输出 / 思考</th><th class="num">平均耗时</th><th class="num">占比</th></tr></thead>
              <tbody>${byScene.map((s) => `
                <tr class="is-clickable" data-usage-scene="${escapeHtml(s.scene || "")}">
                  <td><strong>${escapeHtml(usageSceneFriendlyLabel(s.scene, s.label))}</strong></td>
                  <td><span class="mini-badge">${escapeHtml(labelUsageKind(s.call_kind))}</span></td>
                  <td class="num">${escapeHtml(formatUsageInt(s.total_calls || 0))}</td>
                  <td class="num"><strong>${escapeHtml(formatUsageInt(s.total_tokens || 0))}</strong></td>
                  <td class="num">${escapeHtml(formatUsageInt(s.input_tokens || 0))} / ${escapeHtml(formatUsageRate(s.cache_hit_rate, "暂无"))}</td>
                  <td class="num">${escapeHtml(formatUsageInt(s.output_tokens || 0))} / ${escapeHtml(formatUsageInt(s.reasoning_tokens || 0))}</td>
                  <td class="num">${escapeHtml(formatUsageLatency(s.avg_latency_ms))}</td>
                  <td class="num">${escapeHtml(Number(s.share_pct || 0).toFixed(1))}%</td>
                </tr>
              `).join("")}</tbody>
            </table>
          </div>
        `;
      }
    }

    // 3. Model table
    const modelPane = $("usage-detail-model");
    if (modelPane) {
      if (byModel.length === 0) {
        modelPane.innerHTML = renderUsageEmptyState("暂无模型明细数据", "切换时间窗口或触发模型调用后将在此展示各模型消耗统计。");
      } else {
        modelPane.innerHTML = `
          <div class="usage-table-wrap">
            <table class="usage-table">
              <thead><tr><th>模型渠道</th><th class="num">调用次数</th><th class="num">总 Token</th><th class="num">输入 / 缓存命中</th><th class="num">输出 / 思考</th><th class="num">平均耗时</th><th class="num">占比</th></tr></thead>
              <tbody>${byModel.map((m) => `
                <tr class="is-clickable" data-usage-model="${escapeHtml(m.model_key || "")}">
                  <td><strong>${escapeHtml(m.model_key || m.model_name || "默认模型")}</strong></td>
                  <td class="num">${escapeHtml(formatUsageInt(m.total_calls || 0))}</td>
                  <td class="num"><strong>${escapeHtml(formatUsageInt(m.total_tokens || 0))}</strong></td>
                  <td class="num">${escapeHtml(formatUsageInt(m.input_tokens || 0))} / ${escapeHtml(formatUsageRate(m.cache_hit_rate, "暂无"))}</td>
                  <td class="num">${escapeHtml(formatUsageInt(m.output_tokens || 0))} / ${escapeHtml(formatUsageInt(m.reasoning_tokens || 0))}</td>
                  <td class="num">${escapeHtml(formatUsageLatency(m.avg_latency_ms))}</td>
                  <td class="num">${escapeHtml(Number(m.share_pct || 0).toFixed(1))}%</td>
                </tr>
              `).join("")}</tbody>
            </table>
          </div>
        `;
      }
    }

    // 4. Daily table
    const dailyPane = $("usage-detail-daily");
    if (dailyPane) {
      if (daily.length === 0) {
        dailyPane.innerHTML = renderUsageEmptyState("暂无每日明细数据", "切换时间窗口或产生调用后将在此展示每日汇总。");
      } else {
        dailyPane.innerHTML = `
          <div class="usage-table-wrap">
            <table class="usage-table">
              <thead><tr><th>日期</th><th class="num">总调用</th><th class="num">已确认 / 未确认</th><th class="num">失败</th><th class="num">总 Token</th><th class="num">缓存输入</th><th class="num">输出 Token</th><th class="num">平均耗时</th></tr></thead>
              <tbody>${[...daily].reverse().map((d) => `
                <tr class="is-clickable" data-usage-day="${escapeHtml(d.day || "")}">
                  <td><strong class="tabular">${escapeHtml(d.day || d.label || "")}</strong></td>
                  <td class="num">${escapeHtml(formatUsageInt(d.total_calls || 0))}</td>
                  <td class="num">${escapeHtml(formatUsageInt(d.reported_calls || 0))} / ${escapeHtml(formatUsageInt(d.unconfirmed_calls || 0))}</td>
                  <td class="num">${escapeHtml(formatUsageInt(d.error_calls || 0))}</td>
                  <td class="num"><strong>${escapeHtml(formatUsageInt(d.total_tokens || 0))}</strong></td>
                  <td class="num">${escapeHtml(formatUsageInt(d.cached_input_tokens || 0))}</td>
                  <td class="num">${escapeHtml(formatUsageInt(d.output_tokens || 0))}</td>
                  <td class="num">${escapeHtml(formatUsageLatency(d.avg_latency_ms))}</td>
                </tr>
              `).join("")}</tbody>
            </table>
          </div>
        `;
      }
    }
  }

  function renderTokenUsage() {
    const data = state.usage.data || {};
    syncUsageControlsUi(data);
    renderUsageDrillBar(data);
    renderUsageHeroAndKpis(data);
    renderUsageTrend(data);
    renderUsageComposition(data);
    syncUsageFilterDropdowns(data);
    renderUsageDetails(data);
  }

  function csvEscapeCell(val) {
    let s = val === null || val === undefined ? "" : String(val);
    if (/^[=+\-@\t\r]/.test(s)) s = `'${s}`;
    if (/[",\r\n]/.test(s)) return `"${s.replace(/"/g, '""')}"`;
    return s;
  }

  function exportTokenUsageCsv() {
    const data = state.usage.data;
    if (!data) {
      showToast("请先加载用量统计数据", "warning");
      return;
    }
    const tab = state.usage.detailTab || "recent";
    let headers = [];
    let rows = [];
    if (tab === "scene") {
      headers = ["功能场景", "类型", "调用次数", "总Token", "输入Token", "缓存命中Token", "输出Token", "思考Token", "平均耗时ms", "占比%"];
      rows = (data.by_scene || []).map((s) => [
        usageSceneFriendlyLabel(s.scene, s.label),
        labelUsageKind(s.call_kind),
        s.total_calls || 0,
        s.total_tokens || 0,
        s.input_tokens || 0,
        s.cached_input_tokens || 0,
        s.output_tokens || 0,
        s.reasoning_tokens || 0,
        s.avg_latency_ms || 0,
        Number(s.share_pct || 0).toFixed(1),
      ]);
    } else if (tab === "model") {
      headers = ["模型渠道", "调用次数", "总Token", "输入Token", "缓存命中Token", "输出Token", "思考Token", "平均耗时ms", "占比%"];
      rows = (data.by_model || []).map((m) => [
        m.model_key || m.model_name || "",
        m.total_calls || 0,
        m.total_tokens || 0,
        m.input_tokens || 0,
        m.cached_input_tokens || 0,
        m.output_tokens || 0,
        m.reasoning_tokens || 0,
        m.avg_latency_ms || 0,
        Number(m.share_pct || 0).toFixed(1),
      ]);
    } else if (tab === "daily") {
      headers = ["日期", "总调用", "已确认", "未确认", "失败", "总Token", "输入Token", "缓存命中Token", "输出Token", "平均耗时ms"];
      rows = (data.daily || []).map((d) => [
        d.day || "",
        d.total_calls || 0,
        d.reported_calls || 0,
        d.unconfirmed_calls || 0,
        d.error_calls || 0,
        d.total_tokens || 0,
        d.input_tokens || 0,
        d.cached_input_tokens || 0,
        d.output_tokens || 0,
        d.avg_latency_ms || 0,
      ]);
    } else {
      headers = ["时间", "功能场景", "类型", "模型渠道", "状态", "口径", "总Token", "输入Token", "缓存命中Token", "缓存写入Token", "输出Token", "思考Token", "耗时ms", "平台", "错误类型"];
      rows = (data.recent || []).map((r) => [
        formatUsageCallTime(r.created_at),
        usageSceneFriendlyLabel(r.scene, r.scene_label),
        labelUsageKind(r.call_kind),
        r.model_key || r.model_name || "",
        r.status || "ok",
        r.usage_source || "",
        r.total_tokens || 0,
        r.input_tokens || 0,
        r.cached_input_tokens || 0,
        r.cache_write_tokens || 0,
        r.output_tokens || 0,
        r.reasoning_tokens || 0,
        r.latency_ms || 0,
        r.platform || "",
        r.error_type || "",
      ]);
    }

    if (rows.length === 0) {
      showToast("当前视图没有可导出的统计记录", "info");
      return;
    }
    const csvLines = [
      headers.map(csvEscapeCell).join(","),
      ...rows.map((row) => row.map(csvEscapeCell).join(",")),
    ];
    const csvContent = `\uFEFF${csvLines.join("\r\n")}\r\n`;
    const blob = new Blob([csvContent], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    const stamp = state.usage.date || todayLocalIsoDate();
    a.href = url;
    a.download = `video-watch-token-usage-${state.usage.period || "7d"}-${tab}-${stamp}.csv`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast(`已导出 ${rows.length} 条记录到 CSV（UTF-8）`, "success", 2400);
  }

  function clearUsageDrilldown() {
    if (state.usage.period === "date") state.usage.period = "7d";
    state.usage.date = "";
    state.usage.hour = "";
    state.usage.scene = "";
    state.usage.model = "";
    state.usage.status = "all";
    state.usage.q = "";
    loadTokenUsage(true);
  }

  let roomAccessRequest = 0;
  let currentRoomOwner = "";

  function closeRoomAccess() {
    roomAccessRequest += 1;
    const toggle = $("room-access-toggle");
    const panel = $("room-access-panel");
    const list = $("room-access-list");
    const stateEl = $("room-access-state");
    if (toggle) {
      toggle.setAttribute("aria-expanded", "false");
      toggle.textContent = "管理";
    }
    if (panel) panel.hidden = true;
    if (list) list.replaceChildren();
    if (stateEl) stateEl.textContent = "";
  }

  const ROOM_ACCESS_GRANT_LABELS = {
    "2h": "授权 2 小时",
    "24h": "授权 24 小时",
    "never": "长期授权",
  };

  function getSelectedRoomAccessDuration() {
    const sel = $("room-access-duration");
    const val = sel ? String(sel.value || "2h") : "2h";
    return Object.prototype.hasOwnProperty.call(ROOM_ACCESS_GRANT_LABELS, val) ? val : "2h";
  }

  function formatRoomAccessRemaining(target) {
    if (!target.active) return "";
    if (target.never_expire || target.duration_mode === "never") {
      return " · 长期有效（不自动过期）";
    }
    const minutes = Math.max(1, Math.ceil((Number(target.seconds_left) || 0) / 60));
    if (minutes >= 120) {
      return " · 剩余约 " + Math.ceil(minutes / 60) + " 小时";
    }
    return " · 剩余约 " + minutes + " 分钟";
  }

  function syncRoomAccessGrantButtons() {
    const list = $("room-access-list");
    if (!list) return;
    const labelText = ROOM_ACCESS_GRANT_LABELS[getSelectedRoomAccessDuration()] || "授权 2 小时";
    list.querySelectorAll('button[data-room-grant-btn="1"]').forEach((btn) => {
      const targetLabel = btn.getAttribute("data-target-label") || "";
      btn.textContent = labelText;
      btn.setAttribute("aria-label", labelText + (targetLabel ? " · " + targetLabel : ""));
    });
  }

  async function updateRoomAccess(action = "list", selector = "", focusIndex = -1) {
    const request = ++roomAccessRequest;
    const panel = $("room-access-panel");
    const list = $("room-access-list");
    const status = $("room-access-state");
    const refresh = $("room-access-refresh");
    const durationSel = $("room-access-duration");
    const chosenDuration = getSelectedRoomAccessDuration();
    panel.setAttribute("aria-busy", "true");
    status.textContent = action === "list" ? "正在确认登录账号与私聊窗口…" : "正在更新授权…";
    refresh.disabled = true;
    if (durationSel) durationSel.disabled = true;
    list.querySelectorAll("button").forEach((button) => { button.disabled = true; });
    try {
      const payload = action === "grant"
        ? { action, selector, duration: chosenDuration }
        : { action, selector };
      const data = await apiPost("bilibili/room-access", payload);
      if (request !== roomAccessRequest) return;
      const targets = data.targets || [];
      list.replaceChildren();
      status.textContent = !data.available ? "请先登录 B 站账号。"
        : !targets.length ? "未找到可用的私聊窗口。请确认陪伴插件已开启，并已选择对应账号和角色。"
        : action === "grant" ? (chosenDuration === "never" ? "已开启长期有效授权，可随时撤销。" : "授权已开启，可随时撤销。")
        : action === "revoke" ? "已撤销授权。"
        : "请选择允许使用当前账号的窗口。";
      const grantBtnLabel = ROOM_ACCESS_GRANT_LABELS[getSelectedRoomAccessDuration()] || "授权 2 小时";
      targets.forEach((target, index) => {
        const row = document.createElement("div");
        row.className = "room-access-entry";
        const label = document.createElement("span");
        label.textContent = target.label + formatRoomAccessRemaining(target);
        const button = document.createElement("button");
        button.type = "button";
        button.className = "btn btn-sm " + (target.active ? "btn-ghost" : "btn-bilibili");
        button.textContent = target.active ? "撤销" : grantBtnLabel;
        if (!target.active) {
          button.setAttribute("data-room-grant-btn", "1");
          button.setAttribute("data-target-label", target.label || "");
        }
        button.setAttribute("aria-label", button.textContent + " · " + target.label);
        button.addEventListener("click", () => {
          updateRoomAccess(target.active ? "revoke" : "grant", target.selector, index);
        });
        row.append(label, button);
        list.append(row);
      });
      if (focusIndex >= 0) list.querySelectorAll("button")[focusIndex]?.focus({ preventScroll: true });
    } catch {
      if (request === roomAccessRequest) {
        list.replaceChildren();
        status.textContent = "账号、窗口或连接发生变化。请刷新后确认当前授权。";
      }
    } finally {
      if (request === roomAccessRequest) {
        panel.removeAttribute("aria-busy");
        refresh.disabled = false;
        if (durationSel) durationSel.disabled = false;
      }
    }
  }

  function bindEvents() {
    window.addEventListener("beforeunload", (ev) => {
      if (!state.settingsDirty) return;
      ev.preventDefault();
      ev.returnValue = "";
    });

    // Always-visible topbar Theme Switcher popover + 6 private_companion themes
    $("btn-theme-menu").addEventListener("click", (ev) => {
      ev.stopPropagation();
      setThemePopoverOpen(!state.themeMenuOpen);
    });
    $("theme-popover").addEventListener("click", (ev) => {
      const opt = ev.target.closest("[data-theme-choice]");
      if (!opt) return;
      const choice = opt.dataset.themeChoice || "courtyard";
      applyThemeChoice(choice, { persist: true, animate: true });
      setThemePopoverOpen(false);
    });
    document.addEventListener("click", (ev) => {
      if (state.themeMenuOpen && !ev.target.closest("#theme-switcher")) {
        setThemePopoverOpen(false);
      }
    });
    window.addEventListener("resize", () => {
      if (state.themeMenuOpen) positionThemePopover();
    });
    window.addEventListener("scroll", () => {
      if (state.themeMenuOpen) positionThemePopover();
    }, { passive: true });

    // Standalone preview quick cycler across all 6 themes
    $("btn-preview-theme").addEventListener("click", () => {
      state.previewSkinIndex = (state.previewSkinIndex + 1) % THEME_ORDER.length;
      applyThemeChoice(THEME_ORDER[state.previewSkinIndex], { persist: true, animate: true });
    });

    // Top tabs
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // KPI Watchlist shortcut
    $("kpi-watchlist-btn").addEventListener("click", () => switchTab("taste"));

    // Top refresh
    $("btn-refresh-all").addEventListener("click", () => refreshAll(false));

    // Overview hero CTA & quick actions
    $("btn-banner-cta").addEventListener("click", (ev) => {
      const action = ev.currentTarget.dataset.action || "wizard";
      switchTab(action);
    });
    $("btn-dy-login").addEventListener("click", () => openQrModal("douyin"));
    $("btn-bili-login").addEventListener("click", () => openQrModal("bilibili"));
    $("room-access-toggle")?.addEventListener("click", () => {
      if (!$("room-access-panel").hidden) {
        closeRoomAccess();
        return;
      }
      $("room-access-panel").hidden = false;
      $("room-access-toggle").setAttribute("aria-expanded", "true");
      $("room-access-toggle").textContent = "收起";
      updateRoomAccess();
    });
    $("room-access-refresh")?.addEventListener("click", () => updateRoomAccess());
    $("room-access-duration")?.addEventListener("change", () => syncRoomAccessGrantButtons());
    $("btn-dy-logout").addEventListener("click", () => handleLogout("douyin"));
    $("btn-bili-logout").addEventListener("click", () => handleLogout("bilibili"));

    $("toggle-overview-dy-dm").addEventListener("change", (ev) => {
      handleToggleDm("douyin", ev.target.checked, ev.target);
    });
    $("btn-goto-bili-qq-settings").addEventListener("click", () => {
      switchTab("settings");
      switchSettingsPage("bili-basic");
      const sec = $("settings-sec-share");
      if (sec) sec.scrollIntoView({ behavior: "smooth", block: "start" });
    });
    $("btn-test-role-gate").addEventListener("click", () => handleTestRoleGate("browse"));
    $("btn-test-comment-gate").addEventListener("click", () => handleTestRoleGate("comment_reply"));
    $("btn-goto-role-gate-settings").addEventListener("click", () => {
      switchTab("settings");
      switchSettingsPage("general-basic");
      const sec = $("settings-sec-role-gate");
      if (sec) sec.scrollIntoView({ behavior: "smooth", block: "start" });
    });

    $("btn-goto-model").addEventListener("click", () => {
      switchTab("wizard");
      switchWizardStep(1);
    });
    $("btn-run-selftest").addEventListener("click", handleSelfTest);
    $("btn-close-selftest").addEventListener("click", () => {
      $("selftest-panel").hidden = true;
    });
    $("btn-reset-all-breakers").addEventListener("click", () => handleResetBreakers(""));
    const dyResetCooldownBtn = $("btn-dy-reset-cooldown");
    if (dyResetCooldownBtn) {
      dyResetCooldownBtn.addEventListener("click", () => handleResetBreakers("browser_captcha"));
    }
    $("btn-clear-breakers-quick").addEventListener("click", () => handleResetBreakers(""));
    const biliEmergBtn = $("btn-bili-emergency-ro");
    if (biliEmergBtn) {
      biliEmergBtn.addEventListener("click", handleToggleBiliEmergencyReadOnly);
    }
    const biliRiskClearBtn = $("btn-bili-risk-clear-cooldowns");
    if (biliRiskClearBtn) {
      biliRiskClearBtn.addEventListener("click", () => handleResetBreakers(""));
    }
    $("btn-open-sandbox-quick").addEventListener("click", () => switchTab("sandbox"));

    // Wizard stepper & nav buttons (4 steps)
    $("btn-wiz-goto-settings").addEventListener("click", () => switchTab("settings"));
    $("btn-wiz-step1-skip").addEventListener("click", () => {
      showWizardNotice("已暂时跳过账号连接，随时可以回到第 1 步扫码或切换视频大脑。", "info");
      switchWizardStep(2);
    });
    $("btn-wiz-goto-sandbox").addEventListener("click", () => switchTab("sandbox"));
    document.querySelectorAll(".step-pill").forEach((pill) => {
      pill.addEventListener("click", () => switchWizardStep(pill.dataset.step));
    });
    document.querySelectorAll("[data-goto-step]").forEach((btn) => {
      btn.addEventListener("click", () => switchWizardStep(btn.dataset.gotoStep));
    });
    $("btn-wizard-finish").addEventListener("click", () => {
      switchTab("overview");
      refreshAll(true);
    });

    // Wizard Step 1 optional LLM slots & disclosure toggle memory
    ["wiz-slot-disclosure", "wiz-rg-disclosure", "wiz-channels-disclosure", "wiz-douyin-disclosure"].forEach((id) => {
      const el = $(id);
      if (el) {
        el.addEventListener("toggle", () => {
          el.dataset.userToggled = "1";
        });
      }
    });
    $("wiz-slot-taste").addEventListener("change", (ev) => {
      handleWizardSlotChange("understanding.taste_provider_id", ev.target.value, "喜好评价模型");
    });
    $("wiz-slot-pick").addEventListener("change", (ev) => {
      handleWizardSlotChange("proactive.pick_provider_id", ev.target.value, "自主挑片模型");
    });

    // Wizard Step 2 plain-Chinese guided toggles
    $("wiz-toggle-auto-browse").addEventListener("change", (ev) => {
      const on = ev.target.checked;
      handleWizardQuickToggle(
        { proactive: { auto_browse_enabled: on } },
        on ? "已开启后台定时自己刷视频" : "已关闭定时刷视频（仅在你发链接时看懂）",
        ev.target
      );
    });
    $("wiz-toggle-role-gate").addEventListener("change", (ev) => {
      const on = ev.target.checked;
      const mode = on ? "auto" : "off";
      $("wiz-rg-mode").value = mode;
      handleWizardQuickToggle(
        { role_gate: { gate_mode: mode } },
        on ? "已开启角色状态门禁（睡眠/忙碌自动忍住）" : "已关闭角色状态门禁",
        ev.target
      );
    });
    $("wiz-toggle-silent-browse").addEventListener("change", (ev) => {
      const on = ev.target.checked;
      handleWizardQuickToggle(
        { role_gate: { allow_silent_browse: on, browse_only_when_shareable: !on } },
        on ? "已允许你在忙时悄悄静默自刷" : "已改为仅在可分享时才刷视频",
        ev.target
      );
    });
    $("wiz-toggle-companion-writeback").addEventListener("change", (ev) => {
      const on = ev.target.checked;
      handleWizardQuickToggle(
        { role_gate: { record_watch_to_companion: on } },
        on ? "已开启高分视频写进陪伴日常与日记" : "已关闭写回陪伴日记",
        ev.target
      );
    });
    $("wiz-toggle-stt").addEventListener("change", (ev) => {
      const on = ev.target.checked;
      handleWizardQuickToggle(
        { understanding: { use_stt_fallback: on } },
        on ? "已开启无字幕语音转文字兜底" : "已关闭语音转文字兜底",
        ev.target
      );
    });
    $("wiz-toggle-ad-filter").addEventListener("change", (ev) => {
      const on = ev.target.checked;
      handleWizardQuickToggle(
        { understanding: { enable_ad_filter: on } },
        on ? "已开启恰饭广告过滤" : "已关闭广告过滤",
        ev.target
      );
    });

    // Wizard Step 3 comment-interact quick toggle, scope, inline whitelist bindings & Step 4 theme strip / eco grid
    $("wiz-toggle-comment-interact").addEventListener("change", (ev) => {
      const on = ev.target.checked;
      handleWizardQuickToggle(
        { comment_interact: { enabled: on } },
        on ? "已开启 B 站评论区 @ 互动（受角色状态门禁把关）" : "已关闭 B 站评论区 @ 互动",
        ev.target
      );
    });
    $("wiz-ci-scope").addEventListener("change", (ev) => {
      handleWizardCiScopeChange(ev.target.value);
    });
    $("btn-wiz-ci-bind-add").addEventListener("click", handleWizardAddBinding);
    $("wiz-ci-bind-mid").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        handleWizardAddBinding();
      }
    });
    $("wiz-ci-bindings-pills").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-wiz-unbind-mid]");
      if (btn) handleWizardRemoveBinding(btn.dataset.wizUnbindMid);
    });
    document.querySelectorAll("[data-wiz-theme]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const choice = btn.dataset.wizTheme || "courtyard";
        applyThemeChoice(choice, { persist: true, animate: true });
        const label = choice === "auto"
          ? "跟随宿主明暗"
          : (THEME_META[choice]?.label || choice);
        showWizardNotice(`已切换为「${label}」主题并自动保存到本地配置，下次打开也会保持这套配色。`, "ok");
      });
    });
    $("wiz-eco-grid").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-wiz-jump-tab]");
      if (btn) switchTab(btn.dataset.wizJumpTab);
    });
    $("btn-wiz-test-gate").addEventListener("click", () => {
      handleTestRoleGate("browse", $("wiz-gate-result"), $("btn-wiz-test-gate"));
    });
    $("btn-wiz-test-comment-gate").addEventListener("click", () => {
      handleTestRoleGate("comment_reply", $("wiz-gate-result"), $("btn-wiz-test-comment-gate"));
    });
    $("btn-wiz-selftest").addEventListener("click", handleWizardQuickSelftest);

    // Wizard Step 1 QR & emergency import
    $("btn-wiz-dy-qr").addEventListener("click", () => openQrModal("douyin"));
    $("btn-wiz-bili-qr").addEventListener("click", () => openQrModal("bilibili"));
    $("btn-wiz-dy-logout").addEventListener("click", () => handleLogout("douyin"));
    $("btn-wiz-bili-logout").addEventListener("click", () => handleLogout("bilibili"));
    $("btn-wiz-dy-emergency").addEventListener("click", () => {
      handleEmergencyImport($("wiz-dy-emergency-input"), $("btn-wiz-dy-emergency"));
    });

    // Reload providers (shared between Wizard Step 1 & Settings Models sub-page)
    async function handleReloadProvidersList(fromWizard = false) {
      try {
        const data = await apiGet("providers");
        state.providers.chat_providers = Array.isArray(data?.chat_providers) ? data.chat_providers : [];
        state.providers.stt_providers = Array.isArray(data?.stt_providers) ? data.stt_providers : [];
        state.providers.embedding_providers = Array.isArray(data?.embedding_providers) ? data.embedding_providers : [];
        state.providers.active_stt_provider_id = String(data?.active_stt_provider_id || "");
        state.providers.active_embedding_provider_id = String(data?.active_embedding_provider_id || "");
        state.providers.effective_embedding_provider_id = String(data?.effective_embedding_provider_id || "");
        state.providers.decision_supported = Boolean(data?.decision_supported);
        state.providers.decision_providers = Array.isArray(data?.decision_providers) ? data.decision_providers : [];
        state.providers.active_decision_provider_id = String(data?.active_decision_provider_id || "");
        state.providers.configured_decision_provider_id = String(data?.configured_decision_provider_id || "");
        state.providers.effective_decision_provider_id = String(data?.effective_decision_provider_id || "");
        state.providers.effective_decision_supports_multimodal = Boolean(data?.effective_decision_supports_multimodal);
        state.providers.active_chat_provider_id = String(data?.active_chat_provider_id || "");
        state.providers.active_chat_provider_name = String(data?.active_chat_provider_name || "");
        state.providers.configured_long_video_provider_id = String(data?.configured_long_video_provider_id || "");
        state.providers.long_video_threshold_s = Number(data?.long_video_threshold_s || 180);
        populateJudgeProviderSelects();
        populateVisionProviderSelect();
        populateLongVideoProviderSelect();
        populateSttProviderSelect();
        populateEmbeddingProviderSelect();
        populateDecisionProviderSelect();
        populateSmartLlmSlotSelects();
        populateFallbackProviderPicker();
        populateWizardSlotSelects();
        renderWizardIdentityCard();
        renderProviderCards();
        if (fromWizard) showWizardNotice("可用模型列表已刷新。", "info");
        showToast("模型列表已刷新", "success", 1800);
      } catch (err) {
        showToast(err.message || "刷新模型列表失败", "error");
      }
    }
    $("btn-reload-providers").addEventListener("click", () => handleReloadProvidersList(true));
    const settingsRefreshProvBtn = $("btn-settings-refresh-providers");
    if (settingsRefreshProvBtn) {
      settingsRefreshProvBtn.addEventListener("click", () => handleReloadProvidersList(false));
    }
    $("wiz-rg-provider").addEventListener("change", (ev) => {
      ev.currentTarget.dataset.userEdited = "1";
    });
    $("btn-save-wiz-rg").addEventListener("click", handleSaveWizardRoleGate);
    $("wiz-vision-provider-select").addEventListener("change", (ev) => {
      handleSelectProvider(ev.currentTarget.value || "");
    });

    $("btn-reload-friends").addEventListener("click", () => loadFriends(true));
    $("panel-wizard").addEventListener("click", (ev) => {
      const fcard = ev.target.closest(".friend-card");
      if (!fcard) return;
      handleSelectFriend(fcard.dataset.pickPlatform, fcard.dataset.friendId, fcard.dataset.friendName);
    });

    $("btn-set-manual-dy").addEventListener("click", () => {
      const name = $("manual-dy-friend").value.trim();
      if (!name) {
        showToast("请先输入互关好友昵称、抖音数字 ID 或抖音号", "warning");
        return;
      }
      handleSelectFriend("douyin", name, name);
      $("manual-dy-friend").value = "";
    });

    $("toggle-wiz-dy-dm").addEventListener("change", (ev) => {
      handleToggleDm("douyin", ev.target.checked, ev.target);
    });

    // Wizard Step 3 presets, channels & quick watch
    $("preset-cards-grid").addEventListener("click", (ev) => {
      const card = ev.target.closest(".preset-card");
      if (!card) return;
      handleApplyPreset(card.dataset.preset);
    });
    $("btn-save-wiz-channels").addEventListener("click", handleSaveWizardChannels);
    $("btn-wiz-try-watch").addEventListener("click", () => {
      runWatchRequest({
        url: $("wiz-try-url").value,
        depth: "standard",
        mountEl: $("wiz-try-result"),
        loadingEl: null,
        triggerBtn: $("btn-wiz-try-watch"),
      });
    });

    // Tab 03: Watchlist & Taste controls
    $("btn-watchlist-add").addEventListener("click", handleAddWatchlist);
    [$("watchlist-target-input"), $("watchlist-note-input")].forEach((inputEl) => {
      if (!inputEl) return;
      inputEl.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          handleAddWatchlist();
        }
      });
    });
    $("btn-refresh-watchlist").addEventListener("click", () => loadWatchlist());
    document.querySelectorAll("[data-watchlist-state]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.watchlistFilter = btn.dataset.watchlistState || "pending";
        document.querySelectorAll("[data-watchlist-state]").forEach((b) => {
          b.classList.toggle("is-active", b === btn);
        });
        loadWatchlist();
      });
    });
    $("watchlist-list").addEventListener("click", (ev) => {
      const delBtn = ev.target.closest("[data-delete-watchlist-id]");
      if (delBtn) {
        handleDeleteWatchlist(delBtn.dataset.deleteWatchlistId);
        return;
      }
      const watchBtn = ev.target.closest("[data-watch-target]");
      if (watchBtn) {
        const target = watchBtn.dataset.watchTarget || "";
        switchTab("sandbox");
        $("sandbox-url-input").value = target;
        $("sandbox-url-input").dispatchEvent(new Event("input"));
        window.scrollTo({ top: 0, behavior: "smooth" });
      }
    });
    $("btn-refresh-taste").addEventListener("click", () => loadTaste());

    // Tab 03 Card 02b: Editable Persona-Driven Interest Profile
    const btnDraftInterest = $("btn-draft-interest-profile");
    if (btnDraftInterest) btnDraftInterest.addEventListener("click", handleDraftInterestProfile);
    const btnSaveInterest = $("btn-save-interest-profile");
    if (btnSaveInterest) btnSaveInterest.addEventListener("click", handleSaveInterestProfile);
    const btnApplyDraft = $("btn-apply-interest-draft");
    if (btnApplyDraft) btnApplyDraft.addEventListener("click", handleApplyInterestDraft);
    const btnCancelDraft = $("btn-cancel-interest-draft");
    if (btnCancelDraft) {
      btnCancelDraft.addEventListener("click", () => {
        state.interestDraft = null;
        renderInterestDraftPanel();
      });
    }
    const cardInterestProfile = $("card-interest-profile");
    if (cardInterestProfile) {
      cardInterestProfile.addEventListener("click", (ev) => {
        const addBtn = ev.target.closest("[data-add-bucket]");
        if (addBtn) {
          handleAddInterestEntry(addBtn.dataset.addBucket || "");
          return;
        }
        const rmBtn = ev.target.closest("[data-remove-interest-bucket]");
        if (rmBtn) {
          handleRemoveInterestEntry(
            rmBtn.dataset.removeInterestBucket || "",
            parseInt(rmBtn.dataset.removeInterestIdx || "-1", 10)
          );
        }
      });
      ["interests", "dislikes", "explore_seeds"].forEach((bucket) => {
        const inp = $(`interest-input-${bucket}`);
        if (inp) {
          inp.addEventListener("keydown", (ev) => {
            if (ev.key === "Enter") {
              ev.preventDefault();
              handleAddInterestEntry(bucket);
            }
          });
        }
      });
    }

    // Tab 03 Card 04: Bilibili Comment @-Interact controls
    $("toggle-ci-enabled").addEventListener("change", (ev) => {
      handleToggleCommentInteract(ev.target.checked, ev.target);
    });
    $("btn-ci-test-gate").addEventListener("click", () => {
      handleTestRoleGate("comment_reply", $("ci-run-result"), $("btn-ci-test-gate"));
    });
    $("btn-ci-dry-run").addEventListener("click", handleDryRunCommentInteract);
    $("btn-ci-dy-run").addEventListener("click", handleRunDouyinCommentInteract);
    $("btn-ci-dy-goto-settings").addEventListener("click", () => {
      switchTab("settings");
      switchSettingsPage("douyin-advanced");
      const target = $("settings-sec-douyin-comment");
      if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
    });
    $("btn-refresh-ci").addEventListener("click", () => loadCommentInteract());
    $("btn-save-ci-config").addEventListener("click", handleSaveCommentInteractConfig);
    $("ci-reply-provider").addEventListener("change", (ev) => {
      ev.currentTarget.dataset.userEdited = "1";
      const hint = $("ci-reply-provider-hint");
      if (hint) {
        const val = String(ev.currentTarget.value || "").trim();
        if (val) {
          hint.textContent = `已选择评论区回复模型：${resolveProviderDisplayName(val)}（点击「保存互动设置」后生效）。`;
        } else {
          hint.textContent = `留空将自动跟随已绑定私聊的 AstrBot 对话模型，未绑定用户则使用默认对话模型（点击「保存互动设置」后生效）。`;
        }
      }
    });
    $("btn-ci-bind-add").addEventListener("click", handleAddBinding);
    [$("ci-bind-mid"), $("ci-bind-label")].forEach((inputEl) => {
      if (!inputEl) return;
      inputEl.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          handleAddBinding();
        }
      });
    });
    $("ci-bindings-list").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-unbind-mid]");
      if (btn) handleRemoveBinding(btn.dataset.unbindMid);
    });
    const ciRecheckAllBtn = $("btn-ci-recheck-all");
    if (ciRecheckAllBtn) {
      ciRecheckAllBtn.addEventListener("click", () => handleRecheckCommentVisibility("", ciRecheckAllBtn));
    }
    const ciHistoryList = $("ci-history-list");
    if (ciHistoryList) {
      ciHistoryList.addEventListener("click", (ev) => {
        const btn = ev.target.closest("[data-ci-recheck-rpid]");
        if (btn) handleRecheckCommentVisibility(btn.dataset.ciRecheckRpid, btn);
      });
    }

    // Sandbox tab
    $("sandbox-url-input").addEventListener("input", (ev) => {
      const plat = detectUrlPlatform(ev.target.value);
      const badge = $("sandbox-detected-platform");
      if (!plat) {
        badge.hidden = true;
      } else {
        badge.hidden = false;
        badge.className = `platform-tag ${plat === "douyin" ? "tag-douyin" : "tag-bilibili"}`;
        badge.textContent = `已识别：${labelPlatform(plat)}链接`;
      }
    });

    document.querySelectorAll(".depth-picker .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.sandboxDepth = btn.dataset.depth || "standard";
        document.querySelectorAll(".depth-picker .seg-btn").forEach((b) => {
          b.classList.toggle("is-active", b === btn);
        });
      });
    });

    $("btn-sandbox-clear").addEventListener("click", () => {
      $("sandbox-url-input").value = "";
      $("sandbox-detected-platform").hidden = true;
      $("sandbox-result").hidden = true;
      $("sandbox-result").innerHTML = "";
    });

    $("btn-sandbox-watch").addEventListener("click", () => {
      runWatchRequest({
        url: $("sandbox-url-input").value,
        depth: state.sandboxDepth,
        mountEl: $("sandbox-result"),
        loadingEl: $("sandbox-loading"),
        triggerBtn: $("btn-sandbox-watch"),
      });
    });
    [$("sandbox-result"), $("wiz-try-result")].forEach((mountEl) => {
      if (!mountEl) return;
      mountEl.addEventListener("click", (ev) => {
        const copyBtn = ev.target.closest("[data-copy-url]");
        if (copyBtn) {
          handleCopyShareUrl(copyBtn.dataset.copyUrl, copyBtn);
        }
      });
    });

    // History view mode, filters, sort, semantic search, retry, detail modal & pin toggle
    document.querySelectorAll("[data-history-view]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.historyView = btn.dataset.historyView === "list" ? "list" : "wall";
        document.querySelectorAll("[data-history-view]").forEach((b) => {
          b.classList.toggle("is-active", b === btn);
        });
        renderHistory();
      });
    });
    const histFilterState = $("history-filter-state");
    if (histFilterState) {
      histFilterState.addEventListener("change", (ev) => {
        state.historyState = ev.target.value || "all";
        loadHistory();
      });
    }
    const histFilterAffinity = $("history-filter-affinity");
    if (histFilterAffinity) {
      histFilterAffinity.addEventListener("change", (ev) => {
        state.historyAffinity = ev.target.value || "all";
        loadHistory();
      });
    }
    const histFilterSource = $("history-filter-source");
    if (histFilterSource) {
      histFilterSource.addEventListener("change", (ev) => {
        state.historySource = ev.target.value || "all";
        loadHistory();
      });
    }
    const histFilterScore = $("history-filter-score");
    if (histFilterScore) {
      histFilterScore.addEventListener("change", (ev) => {
        state.historyScoreBand = ev.target.value || "all";
        loadHistory();
      });
    }
    document.querySelectorAll("[data-history-platform]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.historyPlatform = btn.dataset.historyPlatform || "all";
        document.querySelectorAll("[data-history-platform]").forEach((b) => {
          b.classList.toggle("is-active", b === btn);
        });
        if (state.historySearchActive && state.historyQuery.trim()) {
          runHistorySearch();
        } else {
          loadHistory();
        }
      });
    });
    document.querySelectorAll("[data-history-sort]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.historySort = btn.dataset.historySort === "ranked" ? "ranked" : "recent";
        document.querySelectorAll("[data-history-sort]").forEach((b) => {
          b.classList.toggle("is-active", b === btn);
        });
        state.historySearchActive = false;
        loadHistory();
      });
    });
    $("history-search").addEventListener("input", (ev) => {
      state.historyQuery = ev.target.value || "";
      const clearBtn = $("btn-history-search-clear");
      if (clearBtn) clearBtn.hidden = !state.historyQuery.trim();
      if (!state.historyQuery.trim() && state.historySearchActive) {
        clearHistorySearch();
      } else if (!state.historySearchActive) {
        renderHistory();
      }
    });
    $("history-search").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        runHistorySearch();
      }
    });
    $("btn-history-search").addEventListener("click", () => runHistorySearch());
    $("btn-history-search-clear").addEventListener("click", clearHistorySearch);
    const limitSel = $("history-limit-select");
    if (limitSel) {
      limitSel.addEventListener("change", (ev) => {
        const nextLim = Math.max(10, Math.min(1000, parseInt(ev.target.value, 10) || 30));
        state.historyLimit = nextLim;
        loadHistory();
      });
    }
    const loadMoreBtn = $("btn-history-load-more");
    if (loadMoreBtn) {
      loadMoreBtn.addEventListener("click", () => {
        const nextLim = Math.min(1000, Math.max(state.historyLimit + 60, state.history.length + 60));
        state.historyLimit = nextLim;
        if (limitSel) {
          const opt = Array.from(limitSel.options).find((o) => Number(o.value) >= nextLim);
          if (opt) limitSel.value = opt.value;
        }
        loadHistory();
      });
    }
    const showAllBtn = $("btn-history-show-all");
    if (showAllBtn) {
      showAllBtn.addEventListener("click", () => {
        state.historyLimit = 1000;
        if (limitSel) limitSel.value = "1000";
        loadHistory();
      });
    }
    $("btn-refresh-history").addEventListener("click", () => {
      if (state.historySearchActive && state.historyQuery.trim()) runHistorySearch();
      else loadHistory();
    });
    $("history-list").addEventListener("click", (ev) => {
      const retryBtn = ev.target.closest("[data-retry-key]");
      if (retryBtn) {
        handleRetryHistory(retryBtn.dataset.retryKey, retryBtn);
        return;
      }
      const pinBtn = ev.target.closest("[data-pin-key]");
      if (pinBtn) {
        handleTogglePin(pinBtn.dataset.pinKey, pinBtn.dataset.pinNext === "true", pinBtn);
        return;
      }
      const copyBtn = ev.target.closest("[data-copy-url]");
      if (copyBtn) {
        handleCopyShareUrl(copyBtn.dataset.copyUrl, copyBtn);
        return;
      }
      const detailTrigger = ev.target.closest("[data-detail-key]");
      if (detailTrigger) {
        openHistoryDetailModal(detailTrigger.dataset.detailKey);
        return;
      }
      const btn = ev.target.closest("[data-rewatch-url]");
      if (!btn) return;
      const url = btn.dataset.rewatchUrl;
      $("sandbox-url-input").value = url;
      $("sandbox-url-input").dispatchEvent(new Event("input"));
      window.scrollTo({ top: 0, behavior: "smooth" });
      runWatchRequest({
        url,
        depth: state.sandboxDepth,
        mountEl: $("sandbox-result"),
        loadingEl: $("sandbox-loading"),
        triggerBtn: $("btn-sandbox-watch"),
      });
    });

    // History Detail Modal controls
    const closeDetailBtn = $("btn-close-detail-modal");
    if (closeDetailBtn) closeDetailBtn.addEventListener("click", closeHistoryDetailModal);
    const detailModalEl = $("history-detail-modal");
    if (detailModalEl) {
      detailModalEl.addEventListener("click", (ev) => {
        if (ev.target === detailModalEl) {
          closeHistoryDetailModal();
          return;
        }
        const closeBtn = ev.target.closest("[data-modal-close-detail]");
        if (closeBtn) {
          closeHistoryDetailModal();
          return;
        }
        const retryBtn = ev.target.closest("[data-modal-retry-key]");
        if (retryBtn) {
          handleRetryHistory(retryBtn.dataset.modalRetryKey, retryBtn);
          return;
        }
        const copyBtn = ev.target.closest("[data-copy-url]");
        if (copyBtn) {
          handleCopyShareUrl(copyBtn.dataset.copyUrl, copyBtn);
        }
      });
    }

    // Memory Governance sub-tabs & actions (Tab 04 Card 03)
    document.querySelectorAll("[data-mem-tab]").forEach((btn) => {
      btn.addEventListener("click", () => switchMemTab(btn.dataset.memTab));
    });
    $("btn-synthesize-topics").addEventListener("click", handleSynthesizeTopics);
    $("btn-refresh-topics").addEventListener("click", () => loadTopics());
    $("btn-refresh-candidates").addEventListener("click", () => loadRefreshCandidates());
    $("refresh-candidates-list").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-refresh-key]");
      if (btn) handleRefreshDigest(btn.dataset.refreshKey, btn);
    });
    $("btn-refresh-rejected").addEventListener("click", () => loadRejectedAndAudit());
    $("rejected-videos-list").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-restore-key]");
      if (btn) handleRestoreRejected(btn.dataset.restoreKey, btn);
    });
    $("archive-days-input").addEventListener("input", (ev) => {
      ev.currentTarget.dataset.userEdited = "1";
    });
    $("archive-imp-input").addEventListener("input", (ev) => {
      ev.currentTarget.dataset.userEdited = "1";
    });
    $("btn-archive-preview").addEventListener("click", () => handleArchiveVideos(true));
    $("btn-archive-execute").addEventListener("click", () => handleArchiveVideos(false));

    // Settings 7-page scoped sub-navigation, live quick search & cross-tab shortcuts
    const settingsSearchInput = $("settings-search");
    if (settingsSearchInput) {
      settingsSearchInput.addEventListener("input", () => {
        applySettingsSearch(settingsSearchInput.value);
      });
    }
    const settingsSearchClearBtn = $("btn-settings-search-clear");
    if (settingsSearchClearBtn) {
      settingsSearchClearBtn.addEventListener("click", () => {
        clearSettingsSearch(true);
        if (settingsSearchInput) settingsSearchInput.focus();
      });
    }
    const panelSettingsEl = $("panel-settings");
    if (panelSettingsEl) {
      panelSettingsEl.addEventListener("click", (ev) => {
        const chip = ev.target.closest("[data-settings-q]");
        if (chip && settingsSearchInput) {
          settingsSearchInput.value = chip.dataset.settingsQ || "";
          applySettingsSearch(settingsSearchInput.value);
          settingsSearchInput.focus();
          return;
        }
        const jumpBadge = ev.target.closest("[data-jump-settings-page]");
        if (jumpBadge) {
          const targetPage = jumpBadge.dataset.jumpSettingsPage || "";
          const targetCard = jumpBadge.closest(".card");
          clearSettingsSearch(false);
          switchSettingsPage(targetPage);
          if (targetCard) targetCard.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      });
    }

    const settingsSubnav = $("settings-subnav");
    if (settingsSubnav) {
      settingsSubnav.addEventListener("click", (ev) => {
        const btn = ev.target.closest("[data-settings-page]");
        if (!btn) return;
        if ($("settings-search")?.value) clearSettingsSearch(false);
        switchSettingsPage(btn.dataset.settingsPage || "");
      });
    }
    const embSel = $("cfg-embedding-provider");
    if (embSel) {
      embSel.addEventListener("change", () => {
        updateEmbeddingAvailabilityHint(embSel.value);
      });
    }
    const cfgDecisionSel = $("cfg-decision-provider");
    if (cfgDecisionSel) {
      cfgDecisionSel.addEventListener("change", () => {
        updateDecisionAvailabilityAndCrossSlotHints(cfgDecisionSel.value);
      });
    }
    const cfgDecisionScenesEl = $("cfg-decision-scenes");
    if (cfgDecisionScenesEl) {
      cfgDecisionScenesEl.addEventListener("change", (ev) => {
        const cb = ev.target.closest("[data-decision-scene]");
        if (!cb) return;
        const next = [];
        cfgDecisionScenesEl.querySelectorAll("[data-decision-scene]").forEach((el) => {
          if (el.checked && el.dataset.decisionScene) {
            next.push(el.dataset.decisionScene);
          }
        });
        state.settingsDecisionScenes = normalizeDecisionScenes(next);
        updateDecisionAvailabilityAndCrossSlotHints();
        recomputeSettingsDirty();
      });
    }
    const cfgVisionSel = $("cfg-vision-provider");
    if (cfgVisionSel) {
      cfgVisionSel.addEventListener("change", () => {
        updateVisionAvailabilityHint(cfgVisionSel.value);
      });
    }
    const cfgLongVideoSel = $("cfg-long-video-provider");
    const cfgLongVideoThresh = $("cfg-long-video-threshold");
    if (cfgLongVideoSel) {
      cfgLongVideoSel.addEventListener("change", () => {
        updateLongVideoAvailabilityHint(cfgLongVideoSel.value, cfgLongVideoThresh?.value);
      });
    }
    if (cfgLongVideoThresh) {
      const syncLvHint = () => updateLongVideoAvailabilityHint(cfgLongVideoSel?.value, cfgLongVideoThresh.value);
      cfgLongVideoThresh.addEventListener("input", syncLvHint);
      cfgLongVideoThresh.addEventListener("change", syncLvHint);
    }
    const cfgBiliReplySel = $("cfg-bili-reply-provider");
    if (cfgBiliReplySel) {
      cfgBiliReplySel.addEventListener("change", () => {
        updateBiliReplyProviderHint(cfgBiliReplySel.value);
      });
    }
    const addFallbackBtn = $("btn-cfg-fallback-add");
    if (addFallbackBtn) {
      addFallbackBtn.addEventListener("click", handleAddFallbackProvider);
    }
    const fallbackPillsWrap = $("cfg-fallback-providers-pills");
    if (fallbackPillsWrap) {
      fallbackPillsWrap.addEventListener("click", (ev) => {
        const rmBtn = ev.target.closest("[data-remove-fallback-idx]");
        if (!rmBtn) return;
        const idx = parseInt(rmBtn.dataset.removeFallbackIdx, 10);
        if (!Number.isFinite(idx) || idx < 0 || idx >= state.settingsFallbackProviders.length) return;
        state.settingsFallbackProviders.splice(idx, 1);
        renderFallbackProviderPills();
        setSettingsDirty(true);
      });
    }
    const gotoMemModelsBtn = $("btn-memory-goto-models");
    if (gotoMemModelsBtn) {
      gotoMemModelsBtn.addEventListener("click", () => {
        switchSettingsPage("models");
        const target = $("cfg-embedding-provider");
        if (target) {
          target.scrollIntoView({ behavior: "smooth", block: "center" });
          target.focus();
        }
      });
    }
    const gotoBiliCiBtn = $("btn-settings-goto-bili-ci");
    if (gotoBiliCiBtn) {
      gotoBiliCiBtn.addEventListener("click", () => {
        switchTab("taste");
        const target = $("card-comment-interact");
        if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
      });
    }
    const gotoSkippedUpsBtn = $("btn-settings-goto-skipped-ups");
    if (gotoSkippedUpsBtn) {
      gotoSkippedUpsBtn.addEventListener("click", () => {
        switchTab("taste");
        const target = $("skipped-up-list");
        if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
      });
    }
    const gotoDyWizardBtn = $("btn-settings-goto-dy-wizard");
    if (gotoDyWizardBtn) {
      gotoDyWizardBtn.addEventListener("click", () => {
        switchTab("wizard");
        switchWizardStep(3);
        const det = $("wiz-douyin-disclosure");
        if (det) {
          det.open = true;
          det.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      });
    }

    // Issue #34: Companion share targets picker, auto-mode switch, refresh & invalid cleanup
    const refreshCompanionTargetsBtn = $("btn-refresh-companion-targets");
    if (refreshCompanionTargetsBtn) {
      refreshCompanionTargetsBtn.addEventListener("click", () => {
        loadCompanionTargets(true);
      });
    }
    const autoCompanionCb = $("cfg-companion-targets-auto");
    if (autoCompanionCb) {
      autoCompanionCb.addEventListener("change", () => {
        if (autoCompanionCb.checked) {
          state.settingsCompanionTargets = [];
          renderCompanionTargetsPicker();
          recomputeSettingsDirty();
        } else if (normalizeCompanionTargetIdList(state.settingsCompanionTargets).length === 0) {
          autoCompanionCb.checked = true;
          showToast("直接勾选下方具体私聊对象即可切换为指定模式", "info", 2200);
        }
      });
    }
    const companionTargetsListEl = $("cfg-companion-targets-list");
    if (companionTargetsListEl) {
      companionTargetsListEl.addEventListener("change", (ev) => {
        const cb = ev.target.closest("[data-companion-target-cb]");
        if (!cb) return;
        const tid = String(cb.dataset.companionTargetCb || "").trim();
        if (!tid) return;
        const candidates = getCompanionCandidatePool();
        const hit = matchCompanionCandidate(candidates, tid);
        const cur = normalizeCompanionTargetIdList(state.settingsCompanionTargets);
        let next;
        if (cb.checked) {
          next = cur.includes(tid) ? cur : [...cur, tid];
        } else {
          next = cur.filter((id) => id !== tid && !(hit && hit.umo && id === String(hit.umo).trim()));
        }
        state.settingsCompanionTargets = next;
        renderCompanionTargetsPicker();
        recomputeSettingsDirty();
      });
    }
    const companionInvalidAlertEl = $("cfg-companion-invalid-alert");
    if (companionInvalidAlertEl) {
      companionInvalidAlertEl.addEventListener("click", (ev) => {
        const rmAllBtn = ev.target.closest("[data-remove-all-invalid-companion]");
        if (rmAllBtn) {
          const candidates = getCompanionCandidatePool();
          state.settingsCompanionTargets = normalizeCompanionTargetIdList(state.settingsCompanionTargets)
            .filter((cid) => {
              const hit = matchCompanionCandidate(candidates, cid);
              return Boolean(hit && isCompanionTargetAuthorized(hit));
            });
          renderCompanionTargetsPicker();
          recomputeSettingsDirty();
          showToast("已移除全部异常目标，点击底部「保存设置」后生效", "info", 2400);
          return;
        }
        const rmOneBtn = ev.target.closest("[data-remove-companion-target]");
        if (rmOneBtn) {
          const targetId = String(rmOneBtn.dataset.removeCompanionTarget || "").trim();
          if (!targetId) return;
          state.settingsCompanionTargets = normalizeCompanionTargetIdList(state.settingsCompanionTargets)
            .filter((cid) => cid !== targetId);
          renderCompanionTargetsPicker();
          recomputeSettingsDirty();
          showToast("已移除该异常目标，点击底部「保存设置」后生效", "info", 2200);
        }
      });
    }
    const wizardTargetsBar = $("companion-targets-bar");
    if (wizardTargetsBar) {
      wizardTargetsBar.addEventListener("click", (ev) => {
        const jumpBtn = ev.target.closest("[data-goto-companion-targets]");
        if (!jumpBtn) return;
        switchTab("settings");
        switchSettingsPage("general-basic");
        const box = $("cfg-companion-targets-box");
        if (box) box.scrollIntoView({ behavior: "smooth", block: "center" });
      });
    }

    // Settings form
    const settingsForm = $("settings-form");
    settingsForm.addEventListener("input", (ev) => {
      if (ev.target && ev.target.id === "cfg-fallback-provider-select") return;
      recomputeSettingsDirty();
    });
    settingsForm.addEventListener("change", (ev) => {
      if (ev.target && ev.target.id === "cfg-fallback-provider-select") return;
      if (ev.target && ev.target.type === "checkbox") {
        syncSettingsToggleRows();
        if (ev.target.dataset && ev.target.dataset.cfg === "companion.prefer_private_companion") {
          renderCompanionTargetsPicker();
        }
      }
      recomputeSettingsDirty();
    });
    settingsForm.addEventListener("submit", handleSaveSettings);
    $("btn-settings-reset").addEventListener("click", () => {
      if (state.configSnapshot) {
        populateSettingsForm(state.configSnapshot);
        showToast("已还原未保存的修改", "info", 1800);
      }
    });

    // QR Modal controls
    $("btn-close-qr-modal").addEventListener("click", closeQrModal);
    const qrModeTabs = $("qr-mode-tabs");
    if (qrModeTabs) {
      qrModeTabs.addEventListener("click", (ev) => {
        const btn = ev.target.closest("[data-qr-mode]");
        if (!btn) return;
        setQrMode(btn.dataset.qrMode || "link");
      });
    }
    $("btn-qr-refresh").addEventListener("click", () => {
      if (state.qr.loadingInFlight) return;
      state.qr.autoRefreshCount = 0;
      startQrSession(false);
    });
    $("btn-qr-refresh-overlay").addEventListener("click", () => {
      if (state.qr.loadingInFlight) return;
      state.qr.autoRefreshCount = 0;
      startQrSession(false);
    });
    $("btn-qr-download").addEventListener("click", handleDownloadQrImage);
    $("btn-qr-push-qq").addEventListener("click", handlePushQrToQq);
    $("qr-link-input").addEventListener("click", (ev) => {
      ev.currentTarget.select();
    });
    $("btn-qr-copy-link").addEventListener("click", () => {
      const ok = copyTextInSandbox(state.qr.qrUrl, $("qr-link-input"));
      showToast(
        ok ? "已复制登录链接，粘贴到手机浏览器打开即可确认登录" : "复制受限，已为你全选链接请按 Ctrl+C",
        ok ? "success" : "info",
        3000
      );
    });
    $("btn-qr-copy-deeplink").addEventListener("click", () => {
      const ok = copyTextInSandbox(state.qr.appDeepLink, null);
      showToast(
        ok ? "已复制 App 唤起链接，在手机浏览器地址栏打开可直接唤起 B 站" : "复制受限，请改用上方「复制登录链接」",
        ok ? "success" : "info",
        3200
      );
    });
    const qrFileInput = $("qr-import-file");
    const qrDropzone = $("qr-import-dropzone");
    $("btn-qr-pick-file").addEventListener("click", () => {
      if (qrFileInput) qrFileInput.click();
    });
    if (qrFileInput) {
      qrFileInput.addEventListener("change", () => {
        const f = qrFileInput.files && qrFileInput.files[0];
        if (f) handleQrImportFileObject(f);
        qrFileInput.value = "";
      });
    }
    if (qrDropzone) {
      qrDropzone.addEventListener("dragover", (ev) => {
        ev.preventDefault();
        qrDropzone.classList.add("is-dragover");
      });
      qrDropzone.addEventListener("dragleave", () => {
        qrDropzone.classList.remove("is-dragover");
      });
      qrDropzone.addEventListener("drop", (ev) => {
        ev.preventDefault();
        qrDropzone.classList.remove("is-dragover");
        const f = ev.dataTransfer?.files && ev.dataTransfer.files[0];
        if (f) handleQrImportFileObject(f);
      });
    }
    $("qr-emergency-input").addEventListener("input", (ev) => {
      updateQrImportFormatBadge(ev.currentTarget.value);
    });
    $("btn-qr-emergency-submit").addEventListener("click", () => {
      handleQrEmergencyImport();
    });
    $("qr-modal").addEventListener("click", (ev) => {
      if (ev.target === $("qr-modal")) closeQrModal();
    });

    // Confirm modal controls
    $("btn-close-confirm-modal").addEventListener("click", () => closeConfirm(false));
    $("btn-confirm-cancel").addEventListener("click", () => closeConfirm(false));
    $("btn-confirm-ok").addEventListener("click", () => closeConfirm(true));
    $("confirm-modal").addEventListener("click", (ev) => {
      if (ev.target === $("confirm-modal")) closeConfirm(false);
    });

    // TAB 06: Token Usage Analytics controls
    const usagePeriodTabs = $("usage-period-tabs");
    if (usagePeriodTabs) {
      usagePeriodTabs.addEventListener("click", (ev) => {
        const btn = ev.target.closest("[data-usage-period]");
        if (!btn) return;
        const nextPeriod = btn.dataset.usagePeriod || "7d";
        state.usage.period = nextPeriod;
        state.usage.hour = "";
        if (nextPeriod === "date") {
          state.usage.date = state.usage.date || todayLocalIsoDate();
        } else {
          state.usage.date = "";
        }
        loadTokenUsage(true);
      });
    }
    const usageDatePicker = $("usage-date-picker");
    if (usageDatePicker) {
      usageDatePicker.addEventListener("change", (ev) => {
        const val = String(ev.currentTarget.value || "").trim();
        if (!val) return;
        state.usage.period = "date";
        state.usage.date = val;
        state.usage.hour = "";
        loadTokenUsage(true);
      });
    }
    const usageRefreshBtn = $("btn-usage-refresh");
    if (usageRefreshBtn) {
      usageRefreshBtn.addEventListener("click", () => loadTokenUsage(false));
    }
    const usageExportBtn = $("btn-usage-export-csv");
    if (usageExportBtn) {
      usageExportBtn.addEventListener("click", exportTokenUsageCsv);
    }
    const usageClearDrillBtn = $("btn-usage-clear-drill");
    if (usageClearDrillBtn) {
      usageClearDrillBtn.addEventListener("click", clearUsageDrilldown);
    }
    const usageDrillChips = $("usage-drill-chips");
    if (usageDrillChips) {
      usageDrillChips.addEventListener("click", (ev) => {
        const btn = ev.target.closest("[data-usage-clear-field]");
        if (!btn) return;
        const field = btn.dataset.usageClearField || "";
        if (field === "date") {
          state.usage.period = "7d";
          state.usage.date = "";
          state.usage.hour = "";
        } else if (field === "hour") {
          state.usage.hour = "";
        } else if (field === "scene") {
          state.usage.scene = "";
        } else if (field === "model") {
          state.usage.model = "";
        } else if (field === "status") {
          state.usage.status = "all";
        } else if (field === "q") {
          state.usage.q = "";
        }
        loadTokenUsage(true);
      });
    }
    const usageTrendTabs = $("usage-trend-mode-tabs");
    if (usageTrendTabs) {
      usageTrendTabs.addEventListener("click", (ev) => {
        const btn = ev.target.closest("[data-usage-trend]");
        if (!btn) return;
        state.usage.trendMode = btn.dataset.usageTrend === "hourly" ? "hourly" : "daily";
        if (state.usage.data) renderUsageTrend(state.usage.data);
      });
    }
    const usageCompTabs = $("usage-comp-mode-tabs");
    if (usageCompTabs) {
      usageCompTabs.addEventListener("click", (ev) => {
        const btn = ev.target.closest("[data-usage-comp]");
        if (!btn) return;
        state.usage.compMode = btn.dataset.usageComp === "model" ? "model" : "scene";
        if (state.usage.data) renderUsageComposition(state.usage.data);
      });
    }
    const usageDetailTabs = $("usage-detail-tabs");
    if (usageDetailTabs) {
      usageDetailTabs.addEventListener("click", (ev) => {
        const btn = ev.target.closest("[data-usage-detail]");
        if (!btn) return;
        const nextTab = btn.dataset.usageDetail || "recent";
        if (!["recent", "scene", "model", "daily"].includes(nextTab)) return;
        state.usage.detailTab = nextTab;
        if (state.usage.data) renderUsageDetails(state.usage.data);
      });
    }
    const usageSearchInput = $("usage-search-input");
    if (usageSearchInput) {
      usageSearchInput.addEventListener("input", (ev) => {
        state.usage.q = String(ev.currentTarget.value || "");
        if (state.usage.searchTimer) window.clearTimeout(state.usage.searchTimer);
        state.usage.searchTimer = window.setTimeout(() => {
          state.usage.searchTimer = null;
          loadTokenUsage(true);
        }, 260);
      });
    }
    const usageSceneFilter = $("usage-filter-scene");
    if (usageSceneFilter) {
      usageSceneFilter.addEventListener("change", (ev) => {
        state.usage.scene = String(ev.currentTarget.value || "");
        loadTokenUsage(true);
      });
    }
    const usageModelFilter = $("usage-filter-model");
    if (usageModelFilter) {
      usageModelFilter.addEventListener("change", (ev) => {
        state.usage.model = String(ev.currentTarget.value || "");
        loadTokenUsage(true);
      });
    }
    const usageStatusFilter = $("usage-filter-status");
    if (usageStatusFilter) {
      usageStatusFilter.addEventListener("change", (ev) => {
        state.usage.status = String(ev.currentTarget.value || "all");
        loadTokenUsage(true);
      });
    }
    const usagePanel = $("panel-usage");
    if (usagePanel) {
      usagePanel.addEventListener("click", (ev) => {
        const quickBtn = ev.target.closest("[data-usage-quick-period]");
        if (quickBtn) {
          const qp = quickBtn.dataset.usageQuickPeriod || "7d";
          state.usage.period = qp;
          state.usage.date = "";
          state.usage.hour = "";
          loadTokenUsage(true);
          return;
        }
        const dayBtn = ev.target.closest("[data-usage-day]");
        if (dayBtn) {
          const day = String(dayBtn.dataset.usageDay || "").trim();
          if (!day) return;
          if (state.usage.period === "date" && state.usage.date === day) {
            state.usage.period = "7d";
            state.usage.date = "";
            state.usage.hour = "";
          } else {
            state.usage.period = "date";
            state.usage.date = day;
            state.usage.hour = "";
            state.usage.trendMode = "hourly";
          }
          loadTokenUsage(true);
          return;
        }
        const hourBtn = ev.target.closest("[data-usage-hour]");
        if (hourBtn) {
          const hk = String(hourBtn.dataset.usageHour || "").trim();
          if (!hk) return;
          state.usage.hour = state.usage.hour === hk ? "" : hk;
          state.usage.detailTab = "recent";
          loadTokenUsage(true);
          return;
        }
        const sceneBtn = ev.target.closest("[data-usage-scene]");
        if (sceneBtn) {
          const sc = String(sceneBtn.dataset.usageScene || "").trim();
          if (!sc) return;
          state.usage.scene = state.usage.scene === sc ? "" : sc;
          state.usage.detailTab = "recent";
          loadTokenUsage(true);
          return;
        }
        const modelBtn = ev.target.closest("[data-usage-model]");
        if (modelBtn) {
          const mk = String(modelBtn.dataset.usageModel || "").trim();
          if (!mk) return;
          state.usage.model = state.usage.model === mk ? "" : mk;
          state.usage.detailTab = "recent";
          loadTokenUsage(true);
        }
      });
    }

    // Keyboard shortcuts: Ctrl/Cmd+S saves Settings; Escape closes popovers/modals or clears Settings search
    document.addEventListener("keydown", (ev) => {
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") {
        if (
          state.activeTab === "settings"
          && $("confirm-modal").hidden
          && !state.qr.open
        ) {
          ev.preventDefault();
          if (state.settingsDirty) {
            handleSaveSettings(ev);
          } else {
            showToast("所有设置已与插件同步，无需重复保存", "info", 1600);
          }
        }
        return;
      }
      if (ev.key === "Escape") {
        if (state.themeMenuOpen) setThemePopoverOpen(false);
        else if ($("history-detail-modal") && !$("history-detail-modal").hidden) closeHistoryDetailModal();
        else if (!$("confirm-modal").hidden) closeConfirm(false);
        else if (state.qr.open) closeQrModal();
        else if (state.activeTab === "settings" && $("settings-search")?.value) {
          clearSettingsSearch(true);
        }
      }
    });
  }

  async function boot() {
    if (document.body) {
      document.body.dataset.activeTab = state.activeTab || "overview";
    }
    bindEvents();
    startThemeObserver();
    await initBridge();
    await refreshAll(true);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot, { once: true });
  } else {
    boot();
  }
})();
