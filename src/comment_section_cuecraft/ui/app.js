(function () {
  "use strict";

  const tokenMeta = document.querySelector('meta[name="cuecraft-token"]');
  const TOKEN = tokenMeta ? tokenMeta.content : "";

  const STATUS_TABS = [
    { key: "new", label: "待处理" },
    { key: "drafted", label: "已起草", conditional: true },
    { key: "filtered", label: "已过滤" },
    { key: "handed_off", label: "已交接" },
    { key: "skipped", label: "已跳过" },
    { key: "handled_elsewhere", label: "同号其他分组已处理" },
    { key: "all", label: "全部" },
  ];

  const QUEUE_STATUS_LABELS = {
    new: "待处理",
    drafted: "已起草",
    filtered: "初筛已过滤",
    expired: "超窗旧帖",
    handled_elsewhere: "同号其他分组已处理",
    handed_off: "已交接",
    skipped: "已跳过",
  };

  const DELIVERY_STATUS_META = {
    handed_off: { label: "已交接待发", cls: "ds-neutral" },
    posted: { label: "已在 App 发出", cls: "ds-ok" },
    publicly_verified: { label: "公开可见", cls: "ds-ok" },
    not_visible: { label: "未找到(疑似吞评)", cls: "ds-bad" },
    deleted: { label: "原帖已删", cls: "ds-warn" },
    unknown: { label: "不确定", cls: "ds-neutral" },
  };

  const VISIBILITY_OPTIONS = [
    { key: "visible", label: "公开可见" },
    { key: "not_found", label: "未找到(疑似吞评)" },
    { key: "note_gone", label: "原帖已删" },
    { key: "unknown", label: "不确定" },
  ];

  const PLATFORM_LABELS = {
    xiaohongshu: "小红书",
    douyin: "抖音",
    bilibili: "B站",
    channels: "视频号",
    manual: "手工导入",
  };

  const state = {
    profiles: [],
    summary: { cues: 0, pending: 0, replies: 0, skips: 0, skills: 0 },
    activeCooldown: null,
    currentProfileSlug: "",
    currentStatus: "new",
    searchQuery: "",
    queueItems: [],
    queueCounts: {},
    selectedKey: null, // { platform, note_id }
    detail: null,
    detailLoading: false,
    queueRequestSeq: 0,
    detailRequestSeq: 0,
    actionSignature: "",
    pendingActionId: "",
  };

  /* 安全 DOM 构建辅助：所有文本一律走 textContent / createTextNode */
  function el(tag, opts, children) {
    const node = document.createElement(tag);
    if (opts) {
      if (opts.className) node.className = opts.className;
      if (opts.text != null) node.textContent = String(opts.text);
      if (opts.id) node.id = opts.id;
      if (opts.type) node.type = opts.type;
      if (opts.placeholder != null) node.placeholder = String(opts.placeholder);
      if (opts.value != null) node.value = String(opts.value);
      if (opts.title != null) node.title = String(opts.title);
      if (opts.rows != null) node.rows = opts.rows;
      if (opts.disabled) node.disabled = true;
      if (opts.attrs) {
        for (const [k, v] of Object.entries(opts.attrs)) {
          if (v != null) node.setAttribute(k, String(v));
        }
      }
      if (opts.on) {
        for (const [ev, fn] of Object.entries(opts.on)) {
          node.addEventListener(ev, fn);
        }
      }
    }
    if (Array.isArray(children)) {
      for (const child of children) {
        if (child == null) continue;
        if (typeof child === "string") {
          node.appendChild(document.createTextNode(child));
        } else {
          node.appendChild(child);
        }
      }
    }
    return node;
  }

  function newClientActionId() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    const bytes = new Uint8Array(16);
    if (window.crypto && typeof window.crypto.getRandomValues === "function") {
      window.crypto.getRandomValues(bytes);
    } else {
      for (let i = 0; i < bytes.length; i += 1) {
        bytes[i] = Math.floor(Math.random() * 256);
      }
    }
    return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }

  function getOrCreateActionId(signature) {
    if (state.actionSignature === signature && state.pendingActionId) {
      return state.pendingActionId;
    }
    state.actionSignature = signature;
    state.pendingActionId = newClientActionId();
    return state.pendingActionId;
  }

  function resetActionId() {
    state.actionSignature = "";
    state.pendingActionId = "";
  }

  function isWebUrl(url) {
    return typeof url === "string" && /^https?:\/\//i.test(url.trim());
  }

  function openOriginalUrl(url) {
    if (!isWebUrl(url)) {
      showToast("该条目没有可打开的 http/https 网页链接", "error");
      return;
    }
    window.open(url.trim(), "_blank", "noopener,noreferrer");
  }

  async function copyText(text) {
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (_err) {
      // 降级到 execCommand 兜底
    }
    try {
      const area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.opacity = "0";
      area.style.left = "-9999px";
      document.body.appendChild(area);
      area.select();
      const ok = document.execCommand("copy");
      area.remove();
      return Boolean(ok);
    } catch (_err) {
      return false;
    }
  }

  async function apiPost(path, payload) {
    const resp = await fetch(path, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Cuecraft-Token": TOKEN,
      },
      body: JSON.stringify(payload || {}),
    });
    let data = {};
    try {
      data = await resp.json();
    } catch (_err) {
      data = {};
    }
    if (!resp.ok) {
      const msg = typeof data.error === "string" && data.error
        ? data.error
        : "请求失败（HTTP " + resp.status + "）";
      const err = new Error(msg);
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  function showToast(message, kind) {
    const stack = document.getElementById("toast-stack");
    if (!stack) return;
    const cls = kind === "error"
      ? "toast-item toast-error"
      : kind === "success"
        ? "toast-item toast-success"
        : "toast-item";
    const item = el("div", { className: cls, text: message });
    stack.appendChild(item);
    window.setTimeout(() => {
      item.remove();
    }, kind === "error" ? 5000 : 3200);
  }

  function formatTimestamp(sec) {
    if (!sec || typeof sec !== "number") return "";
    const d = new Date(sec * 1000);
    if (Number.isNaN(d.getTime())) return "";
    const pad = (n) => String(n).padStart(2, "0");
    return (
      d.getFullYear() +
      "-" +
      pad(d.getMonth() + 1) +
      "-" +
      pad(d.getDate()) +
      " " +
      pad(d.getHours()) +
      ":" +
      pad(d.getMinutes())
    );
  }

  function currentProfile() {
    return state.profiles.find((p) => p.slug === state.currentProfileSlug) || null;
  }

  function isSelected(item) {
    return (
      Boolean(state.selectedKey) &&
      state.selectedKey.platform === item.platform &&
      state.selectedKey.note_id === item.note_id
    );
  }

  function invalidateDetailState() {
    state.detailRequestSeq += 1;
    state.selectedKey = null;
    state.detail = null;
    state.detailLoading = false;
    resetActionId();
  }

  function invalidateQueueAndDetailState() {
    state.queueRequestSeq += 1;
    state.queueItems = [];
    state.queueCounts = {};
    invalidateDetailState();
  }

  /* 顶部栏渲染 */
  function renderTopbar() {
    const tabsEl = document.getElementById("profile-tabs");
    const summaryEl = document.getElementById("summary-strip");
    const cooldownEl = document.getElementById("cooldown-banner");

    if (tabsEl) {
      const nodes = state.profiles.map((prof) => {
        const active = prof.slug === state.currentProfileSlug;
        const modeText = prof.mode === "assist" ? "阶段2·辅助起草" : "阶段1·旁观学习";
        const modeCls = prof.mode === "assist" ? "mode-badge mode-assist" : "mode-badge mode-observe";
        return el(
          "button",
          {
            type: "button",
            className: active ? "profile-tab active" : "profile-tab",
            title: prof.description || prof.name,
            on: {
              click: () => {
                if (state.currentProfileSlug === prof.slug) return;
                state.currentProfileSlug = prof.slug;
                state.currentStatus = "new";
                invalidateQueueAndDetailState();
                renderTopbar();
                renderStatusFilters();
                renderQueueList();
                renderDetail();
                loadQueue({ autoSelectFirst: true });
              },
            },
          },
          [
            el("span", { text: prof.name }),
            el("span", { className: "profile-slug", text: prof.slug }),
            el("span", { className: modeCls, text: modeText }),
          ]
        );
      });
      tabsEl.replaceChildren(...nodes);
    }

    if (summaryEl) {
      const s = state.summary || {};
      const items = [
        ["线索", s.cues ?? 0],
        ["待处理", s.pending ?? 0],
        ["回复样本", s.replies ?? 0],
        ["跳过样本", s.skips ?? 0],
        ["生效Skill", s.skills ?? 0],
      ];
      const children = items.map(([label, val]) =>
        el("span", { className: "stat-item" }, [
          el("span", { text: label }),
          el("span", { className: "stat-num", text: String(val) }),
        ])
      );
      summaryEl.replaceChildren(...children);
    }

    if (cooldownEl) {
      if (state.activeCooldown) {
        const cd = state.activeCooldown;
        const platName = PLATFORM_LABELS[cd.platform] || cd.platform;
        const untilStr = formatTimestamp(cd.until);
        cooldownEl.textContent =
          "风控冷却期提醒：" +
          platName +
          " 暂停采集至 " +
          untilStr +
          (cd.reason ? "（原因：" + cd.reason + "）" : "") +
          "。本机旁观回复与手工导入不受影响。";
        cooldownEl.hidden = false;
      } else {
        cooldownEl.textContent = "";
        cooldownEl.hidden = true;
      }
    }
  }

  /* 左侧状态筛选与卡片队列渲染 */
  function renderStatusFilters() {
    const wrap = document.getElementById("status-filters");
    if (!wrap) return;
    const prof = currentProfile();
    const draftedCount = state.queueCounts.drafted || 0;
    const showDrafted = (prof && prof.mode === "assist") || draftedCount > 0 || state.currentStatus === "drafted";

    const buttons = [];
    for (const tab of STATUS_TABS) {
      if (tab.conditional && !showDrafted) continue;
      const count = state.queueCounts[tab.key] ?? 0;
      const active = state.currentStatus === tab.key;
      buttons.push(
        el(
          "button",
          {
            type: "button",
            className: active ? "filter-pill active" : "filter-pill",
            attrs: { role: "tab", "aria-selected": active ? "true" : "false" },
            on: {
              click: () => {
                if (state.currentStatus === tab.key) return;
                state.currentStatus = tab.key;
                state.queueRequestSeq += 1;
                invalidateDetailState();
                renderStatusFilters();
                renderDetail();
                loadQueue({ autoSelectFirst: true });
              },
            },
          },
          [
            el("span", { text: tab.label }),
            el("span", { className: "filter-count", text: String(count) }),
          ]
        )
      );
    }
    wrap.replaceChildren(...buttons);
  }

  function noteTypeBadge(item) {
    if (item.note_type === "video") {
      return el("span", { className: "tag-chip tag-type-video", text: "视频" });
    }
    if (item.note_type === "image" || (item.image_count && item.image_count > 0)) {
      const txt = item.image_count > 0 ? "图文 · " + item.image_count + "图" : "图文";
      return el("span", { className: "tag-chip tag-type-image", text: txt });
    }
    return el("span", { className: "tag-chip", text: "帖子" });
  }

  function renderQueueList() {
    const listEl = document.getElementById("queue-list");
    if (!listEl) return;

    if (!state.currentProfileSlug) {
      listEl.replaceChildren(
        el("div", { className: "empty-box", text: "当前未配置任何关键词分组，请先在 config.toml 中添加分组。" })
      );
      return;
    }

    if (!state.queueItems.length) {
      listEl.replaceChildren(
        el("div", {
          className: "empty-box",
          text: state.searchQuery
            ? "没有匹配当前搜索词的帖子。"
            : "当前筛选状态下暂无帖子，可切换状态或点击右上角「手工导入帖子」。",
        })
      );
      return;
    }

    const cards = state.queueItems.map((item) => {
      const badges = [
        noteTypeBadge(item),
        el("span", {
          className: "tag-chip",
          text: PLATFORM_LABELS[item.platform] || item.platform,
        }),
      ];
      if (item.source_keyword) {
        badges.push(
          el("span", {
            className: "tag-chip tag-keyword",
            text: "#" + item.source_keyword,
          })
        );
      }
      if (item.triage_reason) {
        badges.push(
          el("span", {
            className: "tag-chip tag-triage",
            text: "初筛：" + item.triage_reason,
          })
        );
      }

      const displayTitle =
        (item.title && item.title.trim()) ||
        (item.body && item.body.trim().slice(0, 48)) ||
        "（无标题帖子 " + item.note_id + "）";

      const leftMetaParts = [];
      if (item.author_name) leftMetaParts.push(item.author_name);
      const commentCount = item.comments_count != null ? item.comments_count : 0;
      leftMetaParts.push("评论 " + commentCount);

      const timeStr = formatTimestamp(item.published_at || item.queued_at);

      return el(
        "article",
        {
          className: isSelected(item) ? "cue-card selected" : "cue-card",
          on: {
            click: () => {
              selectCue(item.platform, item.note_id);
            },
          },
        },
        [
          el("div", { className: "cue-card-badges" }, badges),
          el("h3", { className: "cue-card-title", text: displayTitle }),
          el("div", { className: "cue-card-meta" }, [
            el("span", { text: leftMetaParts.join(" · ") }),
            el("span", { text: timeStr }),
          ]),
        ]
      );
    });

    listEl.replaceChildren(...cards);
  }

  /* 右侧详情与操作区渲染 */
  function renderDetail() {
    const container = document.getElementById("detail-container");
    if (!container) return;

    if (state.detailLoading) {
      container.replaceChildren(
        el("div", { className: "panel-card empty-box", text: "正在加载帖子详情…" })
      );
      return;
    }

    if (
      !state.detail ||
      !state.detail.cue ||
      state.detail.profile_key !== state.currentProfileSlug
    ) {
      container.replaceChildren(
        el("div", {
          className: "panel-card empty-box",
          text: "请从左侧列表选择一条求助帖，或点击右上角「手工导入帖子」开始旁观学习。",
        })
      );
      return;
    }

    const detail = state.detail;
    const cue = detail.cue;
    const prof = currentProfile();
    const blocks = [];

    /* 1. 头部信息与打开原帖/复制标题区 */
    blocks.push(buildHeaderSection(cue));

    /* 2. 配图画廊 + 醒目的首图/配图文字区块 */
    const mediaCard = buildMediaAndOcrSection(detail.images || []);
    if (mediaCard) blocks.push(mediaCard);

    /* 3. 原帖正文与已有热评 */
    blocks.push(buildBodyAndCommentsSection(cue, detail.comments || []));

    /* 4. 阶段 2（assist）AI 草稿参考扩展区（前后端双重核验当前分组与详情分组均为 assist） */
    if (
      prof &&
      prof.slug === detail.profile_key &&
      prof.mode === "assist" &&
      detail.mode === "assist"
    ) {
      const assistCard = buildAssistDraftSection(detail, cue);
      if (assistCard) blocks.push(assistCard);
    }

    /* 5. 人工旁观操作区（手工回复 / 先记录再复制 / 跳过胶囊） */
    blocks.push(buildObserveOperationSection(detail, cue, prof));

    /* 6. 已交接帖子的定稿补充与公开可见性抽检区 */
    if (Array.isArray(detail.deliveries) && detail.deliveries.length > 0) {
      blocks.push(buildDeliveriesSection(detail.deliveries, cue, detail.profile_key));
    }

    container.replaceChildren(...blocks);
  }

  function buildHeaderSection(cue) {
    const displayTitle =
      (cue.title && cue.title.trim()) ||
      (cue.body && cue.body.trim().slice(0, 42)) ||
      "（无标题帖子）";

    const metaItems = [];
    metaItems.push("平台：" + (PLATFORM_LABELS[cue.platform] || cue.platform));
    if (cue.author_name) metaItems.push("作者：" + cue.author_name);
    if (cue.likes != null) metaItems.push("赞 " + cue.likes);
    if (cue.collects != null) metaItems.push("藏 " + cue.collects);
    if (cue.comments_count != null) metaItems.push("评 " + cue.comments_count);
    const pubStr = formatTimestamp(cue.published_at || cue.queued_at);
    if (pubStr) metaItems.push("时间：" + pubStr);
    if (cue.source_keyword) metaItems.push("来源词：#" + cue.source_keyword);

    const statusLabel = QUEUE_STATUS_LABELS[cue.status] || cue.status;
    const canOpenWeb = isWebUrl(cue.url);
    const searchTitleText = (cue.title && cue.title.trim()) || (cue.body && cue.body.trim().slice(0, 36)) || cue.note_id;

    const openBtn = el(
      "button",
      {
        type: "button",
        className: "btn btn-sm",
        disabled: !canOpenWeb,
        title: canOpenWeb ? "在新标签页打开规范原帖链接（不携带小号临时凭证）" : "纯手工导入条目无外部网页链接",
        on: {
          click: () => openOriginalUrl(cue.url),
        },
      },
      ["打开原帖 ↗"]
    );

    const copyTitleBtn = el(
      "button",
      {
        type: "button",
        className: "btn btn-sm",
        title: "复制帖子标题，方便直接在主号 App 内搜索定位原帖",
        on: {
          click: async () => {
            const ok = await copyText(searchTitleText);
            if (ok) {
              showToast("已复制标题，可去主号 App 搜索打开", "success");
            } else {
              showToast("自动复制受限，请直接选中标题按 ⌘C / Ctrl+C 复制", "error");
            }
          },
        },
      },
      ["复制标题去 App 搜"]
    );

    return el("section", { className: "panel-card" }, [
      el("div", { className: "detail-header-top" }, [
        el("div", {}, [
          el("h2", { className: "detail-title", text: displayTitle }),
          el(
            "div",
            { className: "detail-meta-row" },
            [
              el("span", { className: "tag-chip", text: "状态：" + statusLabel }),
              ...metaItems.map((m) => el("span", { text: m })),
            ]
          ),
        ]),
        el("div", { className: "detail-actions" }, [copyTitleBtn, openBtn]),
      ]),
    ]);
  }

  function buildMediaAndOcrSection(images) {
    if (!Array.isArray(images) || images.length === 0) return null;

    const cachedImgs = images.filter(
      (img) => typeof img.local_url === "string" && img.local_url.startsWith("/img/")
    );
    const ocrImgs = images.filter(
      (img) => typeof img.ocr_text === "string" && img.ocr_text.trim().length > 0
    );

    if (cachedImgs.length === 0 && ocrImgs.length === 0) return null;

    const children = [
      el("h3", {
        className: "section-heading",
        text: "原帖配图与图片文字（共 " + images.length + " 张）",
      }),
    ];

    if (cachedImgs.length > 0) {
      const thumbs = cachedImgs.map((img) => {
        const altText = "原帖第 " + (Number(img.idx) + 1) + " 张配图";
        const imageNode = el("img", {
          className: "gallery-thumb-img",
          attrs: { src: img.local_url, alt: altText, loading: "lazy" },
        });
        return el(
          "button",
          {
            type: "button",
            className: "gallery-thumb-btn",
            title: "点击放大查看" + altText,
            on: {
              click: () => openLightbox(img.local_url, altText),
            },
          },
          [imageNode]
        );
      });
      children.push(el("div", { className: "image-gallery" }, thumbs));
    }

    if (ocrImgs.length > 0) {
      const ocrRows = ocrImgs.map((img) =>
        el("div", { className: "ocr-item" }, [
          el("span", {
            className: "ocr-index-tag",
            text: Number(img.idx) === 0 ? "首图文字" : "图 " + (Number(img.idx) + 1) + " 文字",
          }),
          document.createTextNode(img.ocr_text.trim()),
        ])
      );
      children.push(
        el("div", { className: "ocr-callout" }, [
          el("div", { className: "ocr-callout-title", text: "首图 / 配图识别文字（核心求助背景）" }),
          ...ocrRows,
        ])
      );
    }

    return el("section", { className: "panel-card" }, children);
  }

  function buildBodyAndCommentsSection(cue, comments) {
    const bodyText = (cue.body && cue.body.trim()) || "（原帖无正文文字，请重点查看上方首图文字或标题）";
    const tags = Array.isArray(cue.tags) ? cue.tags.filter((t) => typeof t === "string" && t.trim()) : [];

    const children = [
      el("h3", { className: "section-heading", text: "帖子正文" }),
      el("div", { className: "post-body", text: bodyText }),
    ];

    if (tags.length > 0) {
      children.push(
        el(
          "div",
          { className: "post-tags" },
          tags.map((t) => el("span", { className: "tag-chip", text: "#" + t.replace(/^#/, "") }))
        )
      );
    }

    children.push(el("div", { className: "divider" }));
    children.push(
      el("h3", {
        className: "section-heading",
        text: "已有热评（" + comments.length + " 条）",
      })
    );

    if (comments.length === 0) {
      children.push(
        el("div", { className: "brand-sub", text: "暂未抓到已有评论，适合作为首评切入专业解答。" })
      );
    } else {
      const commentNodes = comments.map((c) => {
        const isSub = Boolean(c.parent_id);
        const author = c.author_name || "匿名用户";
        const likesStr = c.likes != null ? "赞 " + c.likes : "";
        return el(
          "div",
          { className: isSub ? "comment-item is-reply" : "comment-item" },
          [
            el("div", { className: "comment-head" }, [
              el("span", {
                className: "comment-author",
                text: isSub ? "↳ " + author : author,
              }),
              el("span", { text: likesStr }),
            ]),
            el("div", { className: "comment-text", text: c.text || "" }),
          ]
        );
      });
      children.push(el("div", { className: "comment-list" }, commentNodes));
    }

    return el("section", { className: "panel-card" }, children);
  }

  function buildAssistDraftSection(detail, cue) {
    const boundProfileSlug = detail.profile_key;
    const draft = detail.draft;
    if (draft && typeof draft.draft_text === "string") {
      const fillBtn = el(
        "button",
        {
          type: "button",
          className: "btn btn-indigo btn-sm",
          on: {
            click: () => {
              if (!boundProfileSlug || boundProfileSlug !== state.currentProfileSlug) {
                showToast("分组已切换，请在新分组重新选择帖子", "error");
                return;
              }
              const replyBox = document.getElementById("human-reply-input");
              if (replyBox) {
                replyBox.value = draft.draft_text;
                replyBox.dispatchEvent(new Event("input"));
                replyBox.focus();
                showToast("已将 AI 草稿填入编辑框，请按你的专业判断润色定稿", "success");
              }
            },
          },
        },
        ["填入编辑框"]
      );

      return el("section", { className: "panel-card assist-card" }, [
        el("div", { className: "section-heading" }, [
          el("span", { text: "阶段 2 · AI 草稿参考" }),
          fillBtn,
        ]),
        el("div", { className: "draft-box", text: draft.draft_text }),
        el("div", {
          className: "brand-sub",
          text:
            "模型：" +
            (draft.model || "默认") +
            " · Skill 版本 #" +
            draft.skill_version_id +
            "（你的最终修改会自动作为 Diff 样本用于下一轮蒸馏）",
        }),
      ]);
    }

    if (detail.has_applied_skill) {
      const genBtn = el(
        "button",
        {
          type: "button",
          className: "btn btn-indigo btn-sm",
          on: {
            click: async () => {
              if (!boundProfileSlug || boundProfileSlug !== state.currentProfileSlug) {
                showToast("分组已切换，已取消草稿生成请求", "error");
                return;
              }
              genBtn.disabled = true;
              try {
                await apiPost("/api/draft", {
                  profile_key: boundProfileSlug,
                  platform: cue.platform,
                  note_id: cue.note_id,
                });
                if (
                  boundProfileSlug === state.currentProfileSlug &&
                  state.selectedKey &&
                  state.selectedKey.platform === cue.platform &&
                  state.selectedKey.note_id === cue.note_id
                ) {
                  showToast("已生成 AI 草稿参考", "success");
                  await selectCue(cue.platform, cue.note_id);
                }
              } catch (err) {
                if (boundProfileSlug === state.currentProfileSlug) {
                  showToast(err.message || "生成草稿失败", "error");
                  genBtn.disabled = false;
                }
              }
            },
          },
        },
        ["生成 AI 草稿参考"]
      );

      return el("section", { className: "panel-card assist-card" }, [
        el("div", { className: "action-bar" }, [
          el("span", { className: "brand-sub", text: "阶段 2 辅助起草模式已开启，当前帖子尚无草稿。" }),
          genBtn,
        ]),
      ]);
    }

    return null;
  }

  function buildObserveOperationSection(detail, cue, prof) {
    const boundProfileSlug = detail.profile_key;
    const isAssistContext =
      Boolean(prof) &&
      prof.slug === boundProfileSlug &&
      prof.mode === "assist" &&
      detail.mode === "assist";
    const observations = Array.isArray(detail.observations) ? detail.observations : [];
    const latestObs = observations.length > 0 ? observations[0] : null;
    const supersedesObsId = latestObs ? latestObs.obs_id : null;

    const initialReply = latestObs && latestObs.action === "reply" ? latestObs.human_reply || "" : "";
    const initialNote = latestObs ? latestObs.human_note || "" : "";

    const charCounter = el("span", {
      className: "char-counter",
      text: initialReply.length + " 字",
    });

    const replyTextarea = el("textarea", {
      id: "human-reply-input",
      className: "textarea-input reply-textarea",
      placeholder:
        isAssistContext
          ? "在此修改或撰写最终回复（记录后自动复制到剪贴板，由主号原生粘贴发出）…"
          : "阶段 1 纯手工回复：按你平时的真实语气与专业判断撰写回复，AI 全程静默旁观学习…",
      value: initialReply,
      on: {
        input: () => {
          charCounter.textContent = replyTextarea.value.length + " 字";
        },
      },
    });

    const noteInput = el("input", {
      type: "text",
      className: "text-input",
      placeholder: "可选：记一句旁观备注（例如「只点出核心误区，不推课」或「评论区已有同行答错需纠正」）",
      value: initialNote,
    });

    const recordAndCopyBtn = el(
      "button",
      {
        type: "button",
        className: "btn btn-primary",
        on: {
          click: async () => {
            if (!boundProfileSlug || boundProfileSlug !== state.currentProfileSlug) {
              showToast("当前分组已切换，已阻止跨分组提交", "error");
              return;
            }
            const replyText = replyTextarea.value.trim();
            if (!replyText) {
              showToast("请先输入回复内容再记录并复制", "error");
              replyTextarea.focus();
              return;
            }
            const humanNote = noteInput.value.trim();
            const sig = [
              boundProfileSlug,
              cue.platform,
              cue.note_id,
              "reply",
              replyText,
              humanNote,
              String(supersedesObsId || ""),
            ].join("|");
            const clientActionId = getOrCreateActionId(sig);

            const payload = {
              profile_key: boundProfileSlug,
              platform: cue.platform,
              note_id: cue.note_id,
              action: "reply",
              client_action_id: clientActionId,
              human_reply: replyText,
              human_note: humanNote,
            };
            if (supersedesObsId != null) {
              payload.supersedes_obs_id = supersedesObsId;
            }
            if (isAssistContext && detail.draft && detail.draft.draft_id != null) {
              payload.draft_id = detail.draft.draft_id;
              payload.draft_visible = true;
            }

            recordAndCopyBtn.disabled = true;
            try {
              await apiPost("/api/observe", payload);
              resetActionId();
              const copied = await copyText(replyText);
              if (copied) {
                showToast("已记录旁观样本并复制回复到剪贴板！请去主号原生粘贴发出。", "success");
                if (boundProfileSlug === state.currentProfileSlug) {
                  await refreshAfterAction(boundProfileSlug, cue.platform, cue.note_id, true);
                }
              } else {
                showToast(
                  "样本已安全入库！当前浏览器限制了自动写剪贴板，请直接按 ⌘C / Ctrl+C 复制选中文字。",
                  "error"
                );
                if (boundProfileSlug === state.currentProfileSlug) {
                  await refreshAfterAction(boundProfileSlug, cue.platform, cue.note_id, false);
                  const box = document.getElementById("human-reply-input");
                  if (box) {
                    box.focus();
                    box.select();
                  }
                }
              }
            } catch (err) {
              if (err && err.status === 409) {
                resetActionId();
                showToast(
                  "并发状态冲突（409）：" +
                    (err.message || "该条目状态已更新") +
                    "，正在自动刷新当前队列与详情…",
                  "error"
                );
                await refreshOnConflict(boundProfileSlug, cue.platform, cue.note_id);
                return;
              }
              showToast(err.message || "记录回复失败", "error");
              recordAndCopyBtn.disabled = false;
            }
          },
        },
      },
      [supersedesObsId && latestObs.action === "reply" ? "更新记录并复制回复" : "先记录再复制回复"]
    );

    /* 跳过原因快选胶囊 */
    const reasons =
      prof && Array.isArray(prof.skip_reasons) && prof.skip_reasons.length > 0
        ? prof.skip_reasons
        : ["机构软广", "已被答透", "非求助帖", "不在能力范围", "其他"];

    let selectedReason =
      latestObs && latestObs.action === "skip" && latestObs.skip_reason
        ? latestObs.skip_reason
        : reasons[0];

    const customReasonInput = el("input", {
      type: "text",
      className: "text-input",
      placeholder: "或输入自定义跳过原因…",
      value: reasons.includes(selectedReason) ? "" : selectedReason,
    });

    const capsuleWrap = el("div", { className: "skip-capsules" });
    function renderCapsules() {
      const nodes = reasons.map((r) =>
        el(
          "button",
          {
            type: "button",
            className: selectedReason === r ? "skip-capsule active" : "skip-capsule",
            on: {
              click: () => {
                selectedReason = r;
                customReasonInput.value = "";
                renderCapsules();
              },
            },
          },
          [r]
        )
      );
      capsuleWrap.replaceChildren(...nodes);
    }
    customReasonInput.addEventListener("input", () => {
      const custom = customReasonInput.value.trim();
      if (custom) {
        selectedReason = custom;
        renderCapsules();
      }
    });
    renderCapsules();

    const skipBtn = el(
      "button",
      {
        type: "button",
        className: "btn",
        on: {
          click: async () => {
            if (!boundProfileSlug || boundProfileSlug !== state.currentProfileSlug) {
              showToast("当前分组已切换，已阻止跨分组提交", "error");
              return;
            }
            const finalReason = customReasonInput.value.trim() || selectedReason;
            if (!finalReason) {
              showToast("请选择或填写跳过原因", "error");
              return;
            }
            const humanNote = noteInput.value.trim();
            const sig = [
              boundProfileSlug,
              cue.platform,
              cue.note_id,
              "skip",
              finalReason,
              humanNote,
              String(supersedesObsId || ""),
            ].join("|");
            const clientActionId = getOrCreateActionId(sig);

            const payload = {
              profile_key: boundProfileSlug,
              platform: cue.platform,
              note_id: cue.note_id,
              action: "skip",
              client_action_id: clientActionId,
              skip_reason: finalReason,
              human_note: humanNote,
            };
            if (supersedesObsId != null) {
              payload.supersedes_obs_id = supersedesObsId;
            }
            if (isAssistContext && detail.draft && detail.draft.draft_id != null) {
              payload.draft_id = detail.draft.draft_id;
              payload.draft_visible = true;
            }

            skipBtn.disabled = true;
            try {
              await apiPost("/api/observe", payload);
              resetActionId();
              showToast("已记录跳过样本（" + finalReason + "）", "success");
              if (boundProfileSlug === state.currentProfileSlug) {
                await refreshAfterAction(boundProfileSlug, cue.platform, cue.note_id, true);
              }
            } catch (err) {
              if (err && err.status === 409) {
                resetActionId();
                showToast(
                  "并发状态冲突（409）：" +
                    (err.message || "该条目状态已更新") +
                    "，正在自动刷新当前队列与详情…",
                  "error"
                );
                await refreshOnConflict(boundProfileSlug, cue.platform, cue.note_id);
                return;
              }
              showToast(err.message || "记录跳过失败", "error");
              skipBtn.disabled = false;
            }
          },
        },
      },
      ["跳过此帖"]
    );

    const headText =
      isAssistContext
        ? "人工校正与交接操作"
        : "阶段 1 · 纯人工回复与旁观记录（不展示任何 AI 草稿）";

    return el("section", { className: "panel-card observe-card" }, [
      el("h3", { className: "section-heading", text: headText }),
      latestObs
        ? el("div", {
            className: "brand-sub",
            text:
              "最近一次记录：" +
              (latestObs.action === "reply" ? "人工回复" : "跳过（" + latestObs.skip_reason + "）") +
              " · " +
              formatTimestamp(latestObs.created_at) +
              "（再次提交会自动通过 supersedes 链覆盖旧记录）",
          })
        : null,
      el("div", { className: "field-group" }, [
        el("div", { className: "field-label-row" }, [
          el("label", { attrs: { for: "human-reply-input" }, text: "手工回复正文" }),
          charCounter,
        ]),
        replyTextarea,
      ]),
      el("div", { className: "field-group" }, [
        el("div", { className: "field-label-row" }, [
          el("span", { text: "旁观学习备注（选填）" }),
        ]),
        noteInput,
      ]),
      el("div", { className: "action-bar" }, [
        el("span", { className: "brand-sub", text: "先写入本地 SQLite 样本库，成功后复制剪贴板并自动切下一条" }),
        recordAndCopyBtn,
      ]),
      el("div", { className: "divider" }),
      el("div", { className: "field-label-row" }, [
        el("span", { text: "不适合回复？选择跳过原因（沉淀筛选负样本）" }),
      ]),
      capsuleWrap,
      el("div", { className: "action-bar" }, [customReasonInput, skipBtn]),
    ]);
  }

  function buildDeliveriesSection(deliveries, cue, boundProfileSlug) {
    const latest = deliveries[0];
    const stMeta = DELIVERY_STATUS_META[latest.status] || {
      label: latest.status,
      cls: "ds-neutral",
    };

    const postedTextarea = el("textarea", {
      className: "textarea-input",
      rows: 3,
      placeholder: "若在主号 App 发送前临时改了措辞，可把实际发出的定稿粘贴在这里（蒸馏优先采用定稿）…",
      value: latest.posted_text || latest.human_reply || "",
    });

    const savePostedBtn = el(
      "button",
      {
        type: "button",
        className: "btn btn-sm btn-primary",
        on: {
          click: async () => {
            if (!boundProfileSlug || boundProfileSlug !== state.currentProfileSlug) {
              showToast("当前分组已切换，已取消定稿保存", "error");
              return;
            }
            savePostedBtn.disabled = true;
            try {
              await apiPost("/api/delivery/posted", {
                delivery_id: latest.delivery_id,
                posted_text: postedTextarea.value.trim(),
              });
              showToast("已保存实际发出定稿并标记已发出", "success");
              if (boundProfileSlug === state.currentProfileSlug) {
                await selectCue(cue.platform, cue.note_id);
              }
            } catch (err) {
              showToast(err.message || "保存定稿失败", "error");
              savePostedBtn.disabled = false;
            }
          },
        },
      },
      ["保存实际发出定稿"]
    );

    const checkNoteInput = el("input", {
      type: "text",
      className: "text-input",
      placeholder: "抽检备注（选填，例如：用小号无痕刷新确认排在第三条）",
    });

    const checkBtns = VISIBILITY_OPTIONS.map((opt) =>
      el(
        "button",
        {
          type: "button",
          className: "btn btn-sm",
          on: {
            click: async () => {
              if (!boundProfileSlug || boundProfileSlug !== state.currentProfileSlug) {
                showToast("当前分组已切换，已取消抽检提交", "error");
                return;
              }
              try {
                await apiPost("/api/delivery/check", {
                  delivery_id: latest.delivery_id,
                  result: opt.key,
                  checker: "manual",
                  note: checkNoteInput.value.trim(),
                });
                showToast("已记录公开可见性抽检：" + opt.label, "success");
                if (boundProfileSlug === state.currentProfileSlug) {
                  await selectCue(cue.platform, cue.note_id);
                }
              } catch (err) {
                showToast(err.message || "记录抽检失败", "error");
              }
            },
          },
        },
        [opt.label]
      )
    );

    const checks = Array.isArray(latest.checks) ? latest.checks : [];
    const checkHistoryNodes = checks.map((chk) => {
      const optLabel =
        (VISIBILITY_OPTIONS.find((o) => o.key === chk.result) || {}).label || chk.result;
      const line =
        formatTimestamp(chk.checked_at) +
        " · " +
        optLabel +
        "（" +
        (chk.checker === "small_account" ? "小号核验" : "人工抽检") +
        "）" +
        (chk.note ? " — " + chk.note : "");
      return el("div", { className: "history-row", text: line });
    });

    return el("section", { className: "panel-card" }, [
      el("div", { className: "section-heading" }, [
        el("span", { text: "交接定稿与公开可见性抽检（交接 #" + latest.delivery_id + "）" }),
        el("span", { className: "delivery-status-pill " + stMeta.cls, text: stMeta.label }),
      ]),
      el("div", { className: "field-group" }, [
        el("div", { className: "field-label-row" }, [
          el("span", { text: "实际在 App 发出的定稿文字（posted_text）" }),
          savePostedBtn,
        ]),
        postedTextarea,
      ]),
      el("div", { className: "divider" }),
      el("div", { className: "field-group" }, [
        el("div", { className: "field-label-row" }, [
          el("span", { text: "一键记录公开可见性抽检（防暗限流 / 吞评审计）" }),
        ]),
        checkNoteInput,
        el("div", { className: "check-buttons" }, checkBtns),
      ]),
      checkHistoryNodes.length > 0
        ? el("div", { className: "history-list" }, checkHistoryNodes)
        : null,
    ]);
  }

  /* 数据加载与操作后自动跳转下一条 */
  async function loadMeta() {
    const data = await apiPost("/api/meta", {});
    state.profiles = Array.isArray(data.profiles) ? data.profiles : [];
    state.summary = data.summary || state.summary;
    state.activeCooldown = data.active_cooldown || null;
    if (
      state.profiles.length > 0 &&
      !state.profiles.some((p) => p.slug === state.currentProfileSlug)
    ) {
      state.currentProfileSlug = state.profiles[0].slug;
    }
    renderTopbar();
  }

  async function loadQueue(opts) {
    const options = opts || {};
    if (!state.currentProfileSlug) {
      state.queueItems = [];
      state.queueCounts = {};
      invalidateDetailState();
      renderStatusFilters();
      renderQueueList();
      renderDetail();
      return;
    }
    state.queueRequestSeq += 1;
    const reqSeq = state.queueRequestSeq;
    const reqProfileSlug = state.currentProfileSlug;
    const reqStatus = state.currentStatus;
    const reqSearch = state.searchQuery;
    try {
      const data = await apiPost("/api/queue", {
        profile_key: reqProfileSlug,
        status: reqStatus,
        search: reqSearch,
        limit: 100,
        offset: 0,
      });
      if (
        reqSeq !== state.queueRequestSeq ||
        reqProfileSlug !== state.currentProfileSlug ||
        reqStatus !== state.currentStatus ||
        reqSearch !== state.searchQuery ||
        (data && data.profile_key && data.profile_key !== reqProfileSlug)
      ) {
        return;
      }
      state.queueItems = Array.isArray(data.items) ? data.items : [];
      state.queueCounts = data.counts || {};
      renderStatusFilters();
      renderQueueList();

      if (options.autoSelectFirst) {
        if (state.queueItems.length > 0) {
          await selectCue(state.queueItems[0].platform, state.queueItems[0].note_id);
        } else {
          invalidateDetailState();
          renderDetail();
        }
      }
    } catch (err) {
      if (
        reqSeq !== state.queueRequestSeq ||
        reqProfileSlug !== state.currentProfileSlug
      ) {
        return;
      }
      showToast(err.message || "加载队列失败", "error");
    }
  }

  async function selectCue(platform, noteId) {
    const reqProfileSlug = state.currentProfileSlug;
    if (!reqProfileSlug) return;
    const reqPlatform = platform;
    const reqNoteId = noteId;
    state.detailRequestSeq += 1;
    const reqSeq = state.detailRequestSeq;

    state.selectedKey = { platform: reqPlatform, note_id: reqNoteId };
    state.detail = null;
    state.detailLoading = true;
    resetActionId();
    renderQueueList();
    renderDetail();
    try {
      const detail = await apiPost("/api/cue", {
        profile_key: reqProfileSlug,
        platform: reqPlatform,
        note_id: reqNoteId,
      });
      if (
        reqSeq !== state.detailRequestSeq ||
        reqProfileSlug !== state.currentProfileSlug ||
        !state.selectedKey ||
        state.selectedKey.platform !== reqPlatform ||
        state.selectedKey.note_id !== reqNoteId ||
        !detail ||
        detail.profile_key !== reqProfileSlug
      ) {
        return;
      }
      state.detail = detail;
      state.detailLoading = false;
      renderDetail();
    } catch (err) {
      if (
        reqSeq !== state.detailRequestSeq ||
        reqProfileSlug !== state.currentProfileSlug ||
        !state.selectedKey ||
        state.selectedKey.platform !== reqPlatform ||
        state.selectedKey.note_id !== reqNoteId
      ) {
        return;
      }
      state.detail = null;
      state.detailLoading = false;
      showToast(err.message || "加载帖子详情失败", "error");
      renderDetail();
    }
  }

  async function refreshOnConflict(expectedProfileSlug, platform, noteId) {
    if (!expectedProfileSlug || expectedProfileSlug !== state.currentProfileSlug) {
      return;
    }
    await loadMeta();
    if (expectedProfileSlug !== state.currentProfileSlug) return;
    await loadQueue({ autoSelectFirst: false });
    if (expectedProfileSlug !== state.currentProfileSlug) return;
    await selectCue(platform, noteId);
  }

  async function refreshAfterAction(expectedProfileSlug, prevPlatform, prevNoteId, advanceNext) {
    if (!expectedProfileSlug || expectedProfileSlug !== state.currentProfileSlug) {
      return;
    }
    const oldList = state.queueItems.slice();
    const prevIdx = oldList.findIndex(
      (x) => x.platform === prevPlatform && x.note_id === prevNoteId
    );
    await loadMeta();
    if (expectedProfileSlug !== state.currentProfileSlug) return;
    await loadQueue({ autoSelectFirst: false });
    if (expectedProfileSlug !== state.currentProfileSlug) return;

    if (!advanceNext) {
      await selectCue(prevPlatform, prevNoteId);
      return;
    }

    const stillInList = state.queueItems.find(
      (x) => x.platform === prevPlatform && x.note_id === prevNoteId
    );
    if (!stillInList) {
      if (state.queueItems.length === 0) {
        invalidateDetailState();
        renderQueueList();
        renderDetail();
        return;
      }
      const nextIdx = prevIdx >= 0 ? Math.min(prevIdx, state.queueItems.length - 1) : 0;
      const nextItem = state.queueItems[nextIdx];
      await selectCue(nextItem.platform, nextItem.note_id);
      return;
    }

    const nextCandidate =
      prevIdx >= 0 && prevIdx + 1 < state.queueItems.length
        ? state.queueItems[prevIdx + 1]
        : stillInList;
    await selectCue(nextCandidate.platform, nextCandidate.note_id);
  }

  /* 灯箱与手工导入弹窗绑定 */
  function openLightbox(src, alt) {
    const modal = document.getElementById("lightbox-modal");
    const img = document.getElementById("lightbox-img");
    if (!modal || !img) return;
    if (typeof src !== "string" || !src.startsWith("/img/")) return;
    img.setAttribute("src", src);
    img.setAttribute("alt", alt || "配图预览");
    modal.hidden = false;
  }

  function closeLightbox() {
    const modal = document.getElementById("lightbox-modal");
    const img = document.getElementById("lightbox-img");
    if (!modal || !img) return;
    modal.hidden = true;
    img.removeAttribute("src");
  }

  function openImportModal() {
    const modal = document.getElementById("import-modal");
    const sel = document.getElementById("import-profile");
    if (!modal || !sel) return;
    if (state.profiles.length === 0) {
      showToast("当前还没有配置任何分组，无法导入", "error");
      return;
    }
    const opts = state.profiles.map((p) => {
      const opt = el("option", { value: p.slug, text: p.name + " (" + p.slug + ")" });
      if (p.slug === state.currentProfileSlug) opt.selected = true;
      return opt;
    });
    sel.replaceChildren(...opts);
    modal.hidden = false;
    const titleInput = document.getElementById("import-title");
    if (titleInput) titleInput.focus();
  }

  function closeImportModal() {
    const modal = document.getElementById("import-modal");
    if (modal) modal.hidden = true;
  }

  function bindGlobalEvents() {
    const searchForm = document.getElementById("search-form");
    const searchInput = document.getElementById("search-input");
    if (searchForm && searchInput) {
      searchForm.addEventListener("submit", (ev) => {
        ev.preventDefault();
        state.searchQuery = searchInput.value.trim();
        state.queueRequestSeq += 1;
        invalidateDetailState();
        renderDetail();
        loadQueue({ autoSelectFirst: true });
      });
      searchInput.addEventListener("search", () => {
        if (state.searchQuery !== searchInput.value.trim()) {
          state.searchQuery = searchInput.value.trim();
          state.queueRequestSeq += 1;
          invalidateDetailState();
          renderDetail();
          loadQueue({ autoSelectFirst: true });
        }
      });
    }

    const openImportBtn = document.getElementById("btn-open-import");
    const closeImportBtn = document.getElementById("btn-close-import");
    const cancelImportBtn = document.getElementById("btn-cancel-import");
    const importModal = document.getElementById("import-modal");
    const importForm = document.getElementById("import-form");

    if (openImportBtn) openImportBtn.addEventListener("click", openImportModal);
    if (closeImportBtn) closeImportBtn.addEventListener("click", closeImportModal);
    if (cancelImportBtn) cancelImportBtn.addEventListener("click", closeImportModal);
    if (importModal) {
      importModal.addEventListener("click", (ev) => {
        if (ev.target === importModal) closeImportModal();
      });
    }

    if (importForm) {
      importForm.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        const submitBtn = document.getElementById("btn-submit-import");
        const profileKey = document.getElementById("import-profile").value;
        const title = document.getElementById("import-title").value.trim();
        const url = document.getElementById("import-url").value.trim();
        const authorName = document.getElementById("import-author").value.trim();
        const rawImageTexts = document.getElementById("import-image-texts").value;
        const body = document.getElementById("import-body").value.trim();

        const imageTexts = rawImageTexts
          .split(/\r?\n/)
          .map((s) => s.trim())
          .filter(Boolean);

        if (!title && !url && !body && imageTexts.length === 0) {
          showToast("请至少填写标题、原帖链接、配图文字或正文中的一项", "error");
          return;
        }

        if (submitBtn) submitBtn.disabled = true;
        try {
          const res = await apiPost("/api/import", {
            profile_key: profileKey,
            title: title,
            url: url,
            author_name: authorName,
            image_texts: imageTexts,
            body: body,
          });
          importForm.reset();
          closeImportModal();
          showToast(res.is_new ? "已导入并加入待处理队列" : "该帖子已在队列中，已为你定位", "success");
          state.currentProfileSlug = profileKey;
          state.currentStatus = "new";
          invalidateQueueAndDetailState();
          await loadMeta();
          await loadQueue({ autoSelectFirst: false });
          await selectCue(res.platform, res.note_id);
        } catch (err) {
          showToast(err.message || "导入失败", "error");
        } finally {
          if (submitBtn) submitBtn.disabled = false;
        }
      });
    }

    const lightboxModal = document.getElementById("lightbox-modal");
    const closeLightboxBtn = document.getElementById("btn-close-lightbox");
    if (closeLightboxBtn) closeLightboxBtn.addEventListener("click", closeLightbox);
    if (lightboxModal) {
      lightboxModal.addEventListener("click", (ev) => {
        if (ev.target === lightboxModal) closeLightbox();
      });
    }

    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        closeLightbox();
        closeImportModal();
      }
    });
  }

  async function bootstrap() {
    bindGlobalEvents();
    try {
      await loadMeta();
      await loadQueue({ autoSelectFirst: true });
    } catch (err) {
      showToast(err.message || "连接本机工作台服务失败", "error");
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrap);
  } else {
    bootstrap();
  }
})();
