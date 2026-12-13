# -*- coding: utf-8 -*-
"""AIGC 梳理模式 —— 独立存档 + 画布工作流的后端。

三个生成通道（对话 / 生图 / 生视频）各自独立配置接入点，互不耦合；
本机三合一服务只是「三处填同一地址」的普通用法，不做特殊入口。

存档布局（DATA_DIR/aigc/）：
    projects/<id>.json   画布项目（节点 + 连线）
    elements/<id>.json   元素库元数据
    media/               生成的图片 / 视频文件
"""
import base64 as _b64

import json
import os
import threading
import urllib.error
import urllib.request

from kcore import new_id, now_ms

GEN_TIMEOUT = 1800        # 生图/生视频同步等待上限（对齐服务端 ~30 分钟）
PROBE_TIMEOUT = 8

# AIGC 模式自己的存档格式，与社会模式（kith.society/1，*.kith.json）刻意区分：
# 文件名 *.kith-aigc.json，顶层 schema=kith.aigc/1
AIGC_SCHEMA = "kith.aigc/1"
# 产物级导出格式：只含元素（+媒体 base64），文件名 *.kith-elems.json
ELEM_SCHEMA = "kith.elements/1"


class AigcStore:
    def __init__(self, root: str):
        self.root = root
        self.lock = threading.RLock()
        os.makedirs(os.path.join(root, "projects"), exist_ok=True)
        os.makedirs(os.path.join(root, "elements"), exist_ok=True)
        os.makedirs(os.path.join(root, "media"), exist_ok=True)

    # ── 画布项目 ──
    def _p_path(self, pid):
        return os.path.join(self.root, "projects", pid + ".json")

    def list_projects(self):
        out = []
        for fn in os.listdir(os.path.join(self.root, "projects")):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(self.root, "projects", fn), encoding="utf-8") as f:
                    d = json.load(f)
                out.append({"id": d["id"], "name": d.get("name", ""),
                            "nodeCount": len(d.get("nodes") or []),
                            "updatedAt": d.get("updatedAt", 0)})
            except (ValueError, OSError, KeyError):
                continue
        out.sort(key=lambda x: -x.get("updatedAt", 0))
        return out

    def load_project(self, pid):
        with open(self._p_path(pid), encoding="utf-8") as f:
            return json.load(f)

    def create_project(self, name):
        pid = new_id("aig")
        now = now_ms()
        doc = {"id": pid, "name": name or "未命名画布", "nodes": [], "links": [],
               "createdAt": now, "updatedAt": now}
        self.save_project_doc(doc)
        return doc

    def save_project_doc(self, doc):
        doc["updatedAt"] = now_ms()
        tmp = self._p_path(doc["id"]) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False)
        os.replace(tmp, self._p_path(doc["id"]))

    def delete_project(self, pid):
        p = self._p_path(pid)
        if os.path.isfile(p):
            os.remove(p)
            return True
        return False

    # ── 元素库 ──
    def _e_path(self, eid):
        return os.path.join(self.root, "elements", eid + ".json")

    def list_elements(self):
        out = []
        d = os.path.join(self.root, "elements")
        for fn in os.listdir(d):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(d, fn), encoding="utf-8") as f:
                    out.append(json.load(f))
            except (ValueError, OSError):
                continue
        out.sort(key=lambda x: -x.get("createdAt", 0))
        return out

    def get_element(self, eid):
        p = self._e_path(eid)
        if not os.path.isfile(p):
            return None
        with open(p, encoding="utf-8") as f:
            return json.load(f)

    def save_element(self, el):
        if not el.get("id"):
            el["id"] = new_id("elm")
        if not el.get("createdAt"):
            el["createdAt"] = now_ms()
        tmp = self._e_path(el["id"]) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(el, f, ensure_ascii=False)
        os.replace(tmp, self._e_path(el["id"]))
        return el

    def delete_element(self, eid):
        el = self.get_element(eid)
        if not el:
            return False
        mf = el.get("mediaFile")
        if mf:
            p = os.path.join(self.root, "media", os.path.basename(mf))
            if os.path.isfile(p):
                os.remove(p)
        os.remove(self._e_path(eid))
        return True

    def media_path(self):
        return os.path.join(self.root, "media")


# ── 通道配置 ──
CHANNELS = ("chat", "image", "video")
_CONF_KEY = {"chat": ("aigcChatBase", "aigcChatKey", "aigcChatModel"),
             "image": ("aigcImageBase", "aigcImageKey", "aigcImageModel"),
             "video": ("aigcVideoBase", "aigcVideoKey", "aigcVideoModel")}


def channel_conf(settings, kind):
    """通道最终配置：通道自己填了的字段优先，缺的部分由启用的三合一补齐。"""
    b, k, m = _CONF_KEY[kind]
    base = (settings.state.get(b) or "").strip()
    key = (settings.state.get(k) or "").strip()
    model = (settings.state.get(m) or "").strip()
    if settings.state.get("aigcTripleEnabled"):
        tbase = (settings.state.get("aigcTripleBase") or "").strip()
        if tbase:
            if not base:
                base = tbase
            if not key:
                key = (settings.state.get("aigcTripleKey") or "").strip()
            if not model:
                tk = {"chat": "aigcTripleChatModel", "image": "aigcTripleImageModel",
                      "video": "aigcTripleVideoModel"}[kind]
                model = (settings.state.get(tk) or "").strip()
    return {"baseUrl": base, "apiKey": key, "model": model}


def _auth_headers(key, prefer):
    """优先用户偏好的头，另一个头同时带上以兼容两种网关实现。"""
    h = {"Content-Type": "application/json"}
    if not key:
        return h
    if prefer == "xkey":
        h["X-Key"] = key
        h["Authorization"] = "Bearer " + key
    else:
        h["Authorization"] = "Bearer " + key
        h["X-Key"] = key
    return h


def _request(url, headers, body=None, timeout=PROBE_TIMEOUT, method=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _download(url, headers, timeout=GEN_TIMEOUT):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def probe_channel(kind, base_url, api_key):
    """探测接入点：可达性、服务类型、可用模型列表。"""
    base = (base_url or "").strip().rstrip("/")
    out = {"ok": False, "serviceType": "", "models": [], "error": ""}
    if not base:
        out["error"] = "接入地址为空"
        return out
    hdr = _auth_headers(api_key, "bearer")
    try:
        st = _request(base + "/api/state", hdr)
        if isinstance(st, dict) and ("pipelines" in json.dumps(st)[:200000] or "comfy" in st):
            out["ok"] = True
            out["serviceType"] = "ciyue三合一"
            pipes = ((st.get("gateway") or {}).get("status") or {}).get("pipelines") or {}
            names = sorted(pipes.keys())
            out["models"] = names if names else (["sdxl", "qwen"] if kind == "image" else ["wan5b", "h3"])
            llm = st.get("llm") or {}
            if kind == "chat":
                m = llm.get("model") or llm.get("default")
                out["models"] = [m] if m else []
                if not llm.get("running"):
                    out["error"] = "LLM 服务未启动（仪表盘里先启动）"
                    out["ok"] = True
            return out
    except urllib.error.HTTPError as e:
        if e.code not in (404, 401):
            out["error"] = f"HTTP {e.code}"
            return out
        if e.code == 401:
            out["error"] = "鉴权失败：Key 无效或缺失（401）"
            return out
    except (urllib.error.URLError, OSError, ValueError) as e:
        out["error"] = f"连不上：{e}"
        return out

    # 非三合一 → 按 OpenAI 兼容探测（对话通道；生图/生视频通道也先试试 /v1/models 判断类型）
    try:
        ml = _request(base + "/v1/models", hdr)
        ids = [m.get("id", "") for m in (ml.get("data") or []) if isinstance(m, dict)]
        out["ok"] = True
        out["serviceType"] = "OpenAI兼容"
        out["models"] = ids[:60]
        if kind != "chat" and not ids:
            out["error"] = "该地址只有对话能力，不适合作为生图/生视频接入"
        return out
    except urllib.error.HTTPError as e:
        out["error"] = f"HTTP {e.code}" + ("（Key 无效？）" if e.code == 401 else "")
        return out
    except (urllib.error.URLError, OSError, ValueError) as e:
        out["error"] = f"连不上：{e}"
        return out


def _ext_of(url_or_name, default):
    n = url_or_name.lower()
    for e in ("png", "jpg", "jpeg", "webp", "gif", "mp4", "webm"):
        if n.endswith("." + e):
            return "jpg" if e == "jpeg" else e
    return default


# ── 生成串行队列 ──────────────────────────────────────────────────────────────
# 三合一网关背后是同一台机器（ComfyUI + llama-server），并发只会互相拖慢，
# 所以所有生成请求（对话/生图/生视频）全局排队，一次只跑一个。
_GEN_LOCK = threading.Lock()
_GEN_STATE_LOCK = threading.Lock()
_GEN_STATE = {"running": None, "waiting": []}   # running/waiting 元素: {"kind","title"}


class _GenSlot:
    """一个生成请求占一个队位：先进 waiting，轮到后置 running，跑完释放。"""

    def __init__(self, kind, title):
        self.ticket = {"kind": kind, "title": (title or "")[:40]}

    def __enter__(self):
        with _GEN_STATE_LOCK:
            _GEN_STATE["waiting"].append(dict(self.ticket))
        _GEN_LOCK.acquire()
        with _GEN_STATE_LOCK:
            try:
                _GEN_STATE["waiting"].remove(self.ticket)
            except ValueError:
                pass
            _GEN_STATE["running"] = dict(self.ticket)
        return self

    def __exit__(self, *exc):
        with _GEN_STATE_LOCK:
            _GEN_STATE["running"] = None
        _GEN_LOCK.release()
        return False


def queue_state():
    with _GEN_STATE_LOCK:
        return {"running": dict(_GEN_STATE["running"]) if _GEN_STATE["running"] else None,
                "waiting": [dict(t) for t in _GEN_STATE["waiting"]],
                "position": -1}   # position 由调用方按 ticket 对照 waiting 算


def queue_position(title):
    """给前端轮询：某请求当前是「正在生成」还是排在第几位（0 = 正在跑）。"""
    with _GEN_STATE_LOCK:
        if _GEN_STATE["running"] and _GEN_STATE["running"].get("title") == (title or "")[:40]:
            return {"state": "running", "ahead": 0}
        for i, t in enumerate(_GEN_STATE["waiting"]):
            if t.get("title") == (title or "")[:40]:
                return {"state": "waiting", "ahead": i}
    return {"state": "unknown", "ahead": -1}


def generate(store, settings, kind, body):
    """跑一次生成并落库为元素。全局排队串行（三合一网关一次只跑一个）；失败抛 ValueError。"""
    title = (body.get("title") or body.get("prompt") or "").strip() or kind
    with _GenSlot(kind, title):
        return _generate_now(store, settings, kind, body)


def _generate_now(store, settings, kind, body):
    """实际执行生成（已在队首）。返回 element dict；失败抛 ValueError（带可读信息）。"""
    conf = channel_conf(settings, kind)
    if not conf["baseUrl"]:
        raise ValueError(f"还没有配置「{'对话' if kind == 'chat' else '生图' if kind == 'image' else '生视频'}」接入点（设置 → AIGC 接入）")
    prompt = (body.get("prompt") or "").strip()
    if kind != "chat" and not prompt:
        raise ValueError("提示词不能为空")
    hdr = _auth_headers(conf["apiKey"], "bearer")
    base = conf["baseUrl"].rstrip("/")
    model = (body.get("model") or conf["model"] or "").strip()

    if kind == "chat":
        payload = {"messages": [{"role": "user", "content": prompt}],
                   "max_tokens": int(body.get("maxTokens") or 1024), "stream": False}
        if model:
            payload["model"] = model
        try:
            r = _request(base + "/v1/chat/completions", hdr, payload, timeout=GEN_TIMEOUT)
        except urllib.error.HTTPError as e:
            raise ValueError(_http_msg(e, "对话服务"))
        except (urllib.error.URLError, OSError) as e:
            raise ValueError(f"对话服务连不上：{e}")
        if isinstance(r, dict) and r.get("error"):
            raise ValueError(str(r["error"].get("message") if isinstance(r["error"], dict) else r["error"]))
        msg = {}
        try:
            msg = r["choices"][0]["message"] or {}
        except (KeyError, IndexError, TypeError):
            raise ValueError("对话服务返回结构异常，没有拿到回复内容")
        text = msg.get("content") or ""
        if not text.strip():
            # 思考型模型（qwen3 等）小 Token 预算下可能只产出思考过程
            text = msg.get("reasoning_content") or msg.get("reasoning") or ""
            if text.strip():
                text = text.strip()
        if not text.strip():
            usage = r.get("usage") or {}
            if (usage.get("completion_tokens") or 0) > 0:
                raise ValueError("模型把 Token 全花在思考上、正文为空 —— 调大「对话」节点的 Token 上限，或换非思考模型")
            raise ValueError("模型没有返回任何内容")
        usage = r.get("usage") or {}
        el = {"kind": "text", "title": (body.get("title") or "").strip() or "对话产物",
              "prompt": prompt, "model": model or "(服务端默认)", "text": text,
              "tokensIn": usage.get("prompt_tokens") or 0, "tokensOut": usage.get("completion_tokens") or 0,
              "origin": "gen"}
        return store.save_element(el)

    if kind == "image":
        payload = {"prompt": prompt, "wait": True}
        if model:
            payload["model"] = model
        for k in ("negative", "width", "height", "seed", "steps", "cfg"):
            if body.get(k) not in (None, ""):
                payload[k] = body[k]
        url, path = base + "/api/t2i", "生图服务"
    else:
        payload = {"prompt": prompt, "wait": True}
        if model:
            payload["model"] = model
        for k in ("seconds", "width", "height", "seed"):
            if body.get(k) not in (None, ""):
                payload[k] = body[k]
        url, path = base + "/api/t2v", "生视频服务"
    try:
        r = _request(url, hdr, payload, timeout=GEN_TIMEOUT)
    except urllib.error.HTTPError as e:
        raise ValueError(_http_msg(e, path))
    except (urllib.error.URLError, OSError) as e:
        raise ValueError(f"{path}连不上：{e}")
    outs = r.get("outputs") or []
    files = [o.get("file") for o in outs if isinstance(o, dict) and o.get("file")]
    if not files:
        raise ValueError(f"{path}没有返回产物文件")
    furl = base + "/files/" + files[0].lstrip("/")
    data = _download(furl, hdr, timeout=GEN_TIMEOUT)
    ext = _ext_of(files[0], "mp4" if kind == "video" else "png")
    name = f"elm_{now_ms()}_{new_id('s').split('_')[-1]}.{ext}"
    with open(os.path.join(store.media_path(), name), "wb") as f:
        f.write(data)
    el = {"kind": "image" if kind == "image" else "video", "title": (body.get("title") or "").strip() or prompt[:24],
          "prompt": prompt, "model": model or "(默认)", "mediaFile": name,
          "width": body.get("width") or 0, "height": body.get("height") or 0,
          "seconds": body.get("seconds") or 0, "seed": r.get("seed") or body.get("seed") or 0,
          "sec": r.get("sec") or 0, "origin": "gen"}
    return store.save_element(el)


def probe_triple(base_url, api_key):
    """探测本机三合一：/api/state 一次拉全三类可用模型（对话/生图/生视频）。"""
    base = (base_url or "").strip().rstrip("/")
    out = {"ok": False, "serviceType": "", "chat": [], "image": [], "video": [], "error": ""}
    if not base:
        out["error"] = "接入地址为空"
        return out
    hdr = _auth_headers(api_key, "bearer")
    try:
        st = _request(base + "/api/state", hdr)
    except urllib.error.HTTPError as e:
        out["error"] = f"HTTP {e.code}" + ("（Key 无效？）" if e.code == 401 else "")
        return out
    except (urllib.error.URLError, OSError, ValueError) as e:
        out["error"] = f"连不上：{e}"
        return out
    if not isinstance(st, dict):
        out["error"] = "返回结构异常"
        return out
    llm = st.get("llm") or {}
    pipes = ((st.get("gateway") or {}).get("status") or {}).get("pipelines") or {}
    names = sorted(pipes.keys())
    chat = [llm.get("model") or llm.get("default")] if (llm.get("model") or llm.get("default")) else []
    if not names and not chat:
        out["error"] = "该地址没有 /api/state 三合一特征，不是 ciyue 网关"
        return out
    out["ok"] = True
    out["serviceType"] = "ciyue三合一"
    out["chat"] = chat
    out["image"] = names or ["sdxl", "qwen"]
    out["video"] = names or ["wan5b", "h3"]
    if chat and not llm.get("running", True):
        out["error"] = "LLM 服务未启动（网关仪表盘里先启动），对话通道暂时不可用"
    return out


def _http_msg(e, svc):
    try:
        d = json.loads(e.read().decode("utf-8"))
        return d.get("error") or f"{svc} HTTP {e.code}"
    except Exception:
        return f"{svc} HTTP {e.code}" + ("（Key 无效？）" if e.code == 401 else "")


def aigc_public(el):
    """元素对外 JSON：媒体走 /media/aigc/<file>（局域网开放，手机同步页可直接看）。"""
    out = {k: el.get(k) for k in ("id", "kind", "title", "prompt", "text", "model",
                                  "width", "height", "seconds", "seed", "sec",
                                  "tokensIn", "tokensOut", "origin", "societyRef", "createdAt")}
    if el.get("mediaFile"):
        out["mediaUrl"] = "/media/aigc/" + el["mediaFile"]
    return out


def rename_element(store, eid, title):
    """重命名元素（产物）。空名退回「未命名」。"""
    el = store.get_element(eid)
    if not el:
        raise ValueError("元素不存在")
    el["title"] = (title or "").strip() or "未命名"
    store.save_element(el)
    return aigc_public(el)


def _save_media_b64(store, fname, b64str):
    """落一个 base64 媒体文件，返回新文件名；失败返回 None（元素退化为无媒体）。"""
    ext = os.path.splitext(fname)[1].lstrip(".").lower() or "png"
    if ext not in ("png", "jpg", "jpeg", "webp", "gif", "mp4", "webm"):
        ext = "png"
    if ext == "jpeg":
        ext = "jpg"
    try:
        data = _b64.b64decode(b64str)
        name = f"elm_{now_ms()}_{new_id('s').split('_')[-1]}.{ext}"
        with open(os.path.join(store.media_path(), name), "wb") as f:
            f.write(data)
        return name
    except (ValueError, TypeError, OSError):
        return None


def export_elements(store, ids=None):
    """产物级导出：只导元素（含媒体 base64），不带画布。ids 为空 = 全部。"""
    want = set(ids or [])
    elements = [e for e in store.list_elements() if not want or e.get("id") in want]
    media = {}
    for el in elements:
        mf = el.get("mediaFile")
        if not mf:
            continue
        p = os.path.join(store.media_path(), os.path.basename(mf))
        if os.path.isfile(p):
            with open(p, "rb") as f:
                media[mf] = _b64.b64encode(f.read()).decode("ascii")
    return json.dumps({"schema": ELEM_SCHEMA, "exportedAt": now_ms(),
                       "elements": elements, "media": media},
                      ensure_ascii=False, indent=2)


def import_elements(store, raw):
    """导入产物文件（kith.elements/1）。id 全部重映射，只进元素库不动画布。
    兼容整份 AIGC 存档（kith.aigc/1）：只取其中的元素部分。"""
    text = (raw or "").strip()
    if not text:
        raise ValueError("文件是空的，没有可导入的内容")
    try:
        obj = json.loads(text)
    except ValueError as e:
        raise ValueError(f"这个文件不是合法的 JSON：{e}")
    if not isinstance(obj, dict) or obj.get("schema") not in (ELEM_SCHEMA, AIGC_SCHEMA):
        raise ValueError("这不是 Kith 元素文件（*.kith-elems.json）或 AIGC 存档")
    media_files = obj.get("media") or {}
    n = 0
    for el in obj.get("elements") or []:
        if not isinstance(el, dict):
            continue
        el = dict(el)
        mf = el.get("mediaFile")
        if mf and isinstance(media_files.get(mf), str):
            name = _save_media_b64(store, mf, media_files[mf])
            if name:
                el["mediaFile"] = name
        el["id"] = new_id("elm")
        el["createdAt"] = el.get("createdAt") or now_ms()
        el.pop("societyRef", None)   # 导入的产物视为未收编
        store.save_element(el)
        n += 1
    return {"elements": n}


# ── 存档导出 / 导入 ──────────────────────────────────────────────────────────

def export_archive(store):
    """整份 AIGC 模式存档：全部画布项目 + 元素库 + 媒体文件（base64 内嵌）。"""
    projects = []
    for p in store.list_projects():
        try:
            projects.append(store.load_project(p["id"]))
        except (OSError, ValueError):
            continue
    elements = store.list_elements()
    media = {}
    for el in elements:
        mf = el.get("mediaFile")
        if not mf:
            continue
        p = os.path.join(store.media_path(), os.path.basename(mf))
        if os.path.isfile(p):
            with open(p, "rb") as f:
                media[mf] = _b64.b64encode(f.read()).decode("ascii")
    return json.dumps({"schema": AIGC_SCHEMA, "exportedAt": now_ms(),
                       "projects": projects, "elements": elements, "media": media},
                      ensure_ascii=False, indent=2)


def import_archive(store, raw):
    """导入 AIGC 存档。id 全部重映射（与现有内容互不踩），元素引用同步改写。"""
    text = (raw or "").strip()
    if not text:
        raise ValueError("文件是空的，没有可导入的内容")
    try:
        obj = json.loads(text)
    except ValueError as e:
        raise ValueError(f"这个文件不是合法的 JSON：{e}")
    if not isinstance(obj, dict):
        raise ValueError("这个文件不是合法的 AIGC 存档 JSON")
    if obj.get("schema") != AIGC_SCHEMA:
        if obj.get("schema") == "kith.society/1" or isinstance(obj.get("society"), dict):
            raise ValueError("这是「社会模式」的存档，不是 AIGC 存档。\n"
                             "社会存档用「导入」正常导入即可；AIGC 存档的文件名是 *.kith-aigc.json")
        raise ValueError("这不是 AIGC 存档（顶层缺少 schema=kith.aigc/1）")

    # 先落媒体、发新元素 id，记 旧id → 新id
    eid_map = {}
    media_files = obj.get("media") or {}
    elements = []
    for el in obj.get("elements") or []:
        if not isinstance(el, dict):
            continue
        old_id = str(el.get("id") or "")
        el = dict(el)
        mf = el.get("mediaFile")
        if mf and isinstance(media_files.get(mf), str):
            ext = os.path.splitext(mf)[1].lstrip(".").lower() or "png"
            if ext not in ("png", "jpg", "jpeg", "webp", "gif", "mp4", "webm"):
                ext = "png"
            if ext == "jpeg":
                ext = "jpg"
            try:
                data = _b64.b64decode(media_files[mf])
                name = f"elm_{now_ms()}_{new_id('s').split('_')[-1]}.{ext}"
                with open(os.path.join(store.media_path(), name), "wb") as f:
                    f.write(data)
                el["mediaFile"] = name
            except (ValueError, TypeError, OSError):
                pass  # 媒体损坏不拦导入，元素退化为无媒体
        el["id"] = new_id("elm")
        el["createdAt"] = el.get("createdAt") or now_ms()
        store.save_element(el)
        eid_map[old_id] = el["id"]
        elements.append(el)

    # 画布项目：新项目 id，节点 data.elementId 改写为新元素 id
    pid_map = {}
    projects = []
    for proj in obj.get("projects") or []:
        if not isinstance(proj, dict):
            continue
        old_id = str(proj.get("id") or "")
        nodes = []
        for n in proj.get("nodes") or []:
            if not isinstance(n, dict):
                continue
            n = dict(n)
            d = n.get("data")
            if isinstance(d, dict) and d.get("elementId") in eid_map:
                d = dict(d)
                d["elementId"] = eid_map[d["elementId"]]
                n["data"] = d
            nodes.append(n)
        doc = {"id": new_id("aig"), "name": proj.get("name") or "未命名画布",
               "nodes": nodes, "links": proj.get("links") or [],
               "createdAt": now_ms(), "updatedAt": now_ms()}
        store.save_project_doc(doc)
        pid_map[old_id] = doc["id"]
        projects.append(doc)

    return {"projects": len(pid_map), "elements": len(eid_map)}
