"use strict";

// 公共界面工具。先于各功能脚本加载，不持有具体页面状态。
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function onClick(id, action) {
  $(id)?.addEventListener("click", action);
}

// 监听稳定的父节点，子项可随数据刷新重建。
function onChoice(id, key, action) {
  onClick(id, event => {
    const item = event.target.closest("[data-" + key + "]");
    if (item && event.currentTarget.contains(item)) action(item.dataset[key], item);
  });
}

function markChoice(id, key, value) {
  $(id)?.querySelectorAll("[data-" + key + "]").forEach(item => {
    item.classList.toggle("sel", item.dataset[key] === value);
  });
}

function bindDismiss(maskId, buttonId, close) {
  const mask = $(maskId);
  const dismiss = close || (() => mask.classList.remove("show"));
  onClick(buttonId, dismiss);
  mask?.addEventListener("click", event => {
    if (event.target === mask) dismiss();
  });
}

function _readLS(key, fallback) {
  try { return localStorage.getItem(key) || fallback; }
  catch (_) { return fallback; }
}

function _writeLS(key, value) {
  try { localStorage.setItem(key, value); }
  catch (_) { /* 禁用本地存储时，页面仍能正常运行。 */ }
}

// 接力写稿的冲突响应也携带最新稿件，保留原始响应供它单独处理。
function sendJson(path, body, method = "POST") {
  if (body === undefined) return fetch(path, { method });
  return fetch(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

// 统一 HTTP 错误。成功响应里的业务状态（未登录、忙、待确认等）由对应页面解释。
async function readJson(request) {
  const response = await request;
  let data;
  try {
    data = await response.json();
  } catch (_) {
    if (response.ok) throw new Error("服务端返回格式异常");
  }
  if (!response.ok) {
    const detail = data?.detail;
    const message = [detail, detail?.detail, data?.message, data?.error]
      .find(value => typeof value === "string" && value);
    const error = new Error(message || "HTTP " + response.status);
    error.status = response.status;
    error.needs = detail?.needs;
    throw error;
  }
  return data;
}

function getJson(path, options) {
  return readJson(fetch(path, options));
}

function postJson(path, body, method) {
  return readJson(sendJson(path, body, method));
}

async function copyText(value, button, label) {
  if (!value) return false;
  try {
    await navigator.clipboard.writeText(value);
  } catch (_) {
    const field = document.createElement("textarea");
    field.value = value;
    field.style.cssText = "position:fixed;opacity:0";
    document.body.appendChild(field);
    try {
      field.focus();
      field.select();
      if (!document.execCommand("copy")) return false;
    } catch (_) {
      return false;
    } finally {
      field.remove();
    }
  }
  if (button) {
    const original = button.textContent;
    button.textContent = label || "✓ 已复制";
    setTimeout(() => { button.textContent = original; }, 1800);
  }
  return true;
}
