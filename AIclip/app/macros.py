"""剪贴板宏：Python 脚本 + 触发器。

* 脚本：一段 Python 代码，可用的东西见 TEMPLATE。
* 触发器：剪贴板内容变化时，按一串「匹配条件」（全部满足）决定是否执行一
  串「操作」（运行宏 / 文本替换 / 设置输出文本 / 播放声音 / 通知 / 等候 / 热键…）。

数据存在 data/macros.json，格式：
    {"scripts": [{"name": "...", "code": "..."}],
     "triggers": [{"name": "...", "enabled": true, "event": "clipboard",
                   "conditions": [{"type": "clipboard_text", "compare": "contains",
                                   "value": "...", "case_sensitive": false}, ...],
                   "actions": [{"type": "run_macro", "value": "宏名"}, ...]}]}

老格式（use_text / match_text / regex / proc / script）读进来时会自动转换成新格式。
"""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import time

from .config import DATA_DIR
from . import winutil

MACROS_PATH = DATA_DIR / "macros.json"

TEMPLATE = '''# 可用：
#   text        当前剪贴板文本
#   get_text()  再读一次剪贴板
#   set_text(s) 把 s 写回剪贴板（会进历史）
#   in_history(s) 历史里是否已有正文正好等于 s 的条目（True/False）
#   repeat_count() 当前这段文本这次是第几次被复制（首次=1，再次≥2）
#   repeat_count("锚点") 本次运行里含这个锚点的文本被复制了几次（按包含算，不要求整段相同）
#   reset_repeat_count("锚点") 把含这个锚点的计数清零（配合 repeat_count 做「每N次一循环」）
#   notify(s)   在状态栏提示一句
#
# 例：把英文逗号换成中文逗号
set_text(text.replace(",", "，"))
'''

# 条件比较方式的显示名；顺序就是下拉框里的顺序
COMPARE_LABELS = [
    ("contains", "包含"),
    ("not_contains", "不包含"),
    ("equals", "等于"),
    ("not_equals", "不等于"),
    ("empty", "为空"),
    ("not_empty", "非空"),
    ("regex", "正则表达式"),
    ("wildcard", "通配符（* ?）"),
]
COMPARE_NAME = dict(COMPARE_LABELS)

# 匹配条件种类
COND_TYPES = [
    ("clipboard_text", "剪贴板文本"),
    ("proc_name", "进程文件名"),
    ("cmdline", "进程命令行参数"),
    ("window_title", "窗口文本"),
    ("window_class", "窗口类"),
]
COND_LABEL = dict(COND_TYPES)

# 操作种类（菜单顺序参考 ClipboardFusion）
ACTION_TYPES = [
    ("erase_text", "擦除文本"),
    ("replace_text", "文本替换"),
    ("add_affix", "添加前后缀"),
    ("append_lines", "追加行"),
    ("play_sound", "播放声音"),
    ("notify", "显示通知"),
    ("show_change", "显示文本更改通知"),
    ("strip_formats", "移除非文本格式"),
    ("sleep_ms", "等候"),
    ("hotkey", "运行热键"),
    ("run_macro", "运行宏"),
    ("run_macro_new", "运行宏：新增宏"),
    ("set_text", "设置输出文本"),
]
ACTION_LABEL = dict(ACTION_TYPES)


def parse_hist_indices(val) -> list[int]:
    """把「第几条历史」参数解析成整数列表。兼容旧版单个数字和字符串/列表。"""
    if val is None:
        return []
    if isinstance(val, (list, tuple)):
        toks = val
    elif isinstance(val, (int, float)):
        toks = [val]
    else:
        toks = re.split(r"[,，、\s]+", str(val))
    out: list[int] = []
    for x in toks:
        try:
            n = int(x)
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in out:
            out.append(n)
    return out


def parse_hist_refs(val) -> list[str]:
    """解析前后缀的条目引用：纯数字 = 当前列表第几行，`#ID` = 按条目 ID。
    返回规范化后的 token 列表（如 ["2", "#10084"]），互不重复。"""
    if val is None:
        return []
    if isinstance(val, (list, tuple)):
        toks = [str(x) for x in val]
    elif isinstance(val, (int, float)):
        toks = [str(int(val))]
    else:
        toks = re.split(r"[,，、\s]+", str(val))
    out: list[str] = []
    for t in toks:
        t = str(t).strip()
        if not t:
            continue
        if t.startswith("#"):
            try:
                n = int(t[1:])
            except ValueError:
                continue
            if n > 0:
                tok = f"#{n}"
            else:
                continue
        else:
            try:
                n = int(t)
            except ValueError:
                continue
            if n <= 0:
                continue
            tok = str(n)
        if tok not in out:
            out.append(tok)
    return out


def ref_label(tok: str) -> str:
    """引用在摘要里显示成什么：7 -> 第7条， #10084 -> ID#10084。"""
    tok = str(tok)
    if tok.startswith("#"):
        return "ID#" + tok[1:]
    return f"第{tok}条"


def load_macros() -> dict:
    try:
        raw = json.loads(MACROS_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError
    except Exception:
        raw = {}
    scripts = [s for s in raw.get("scripts", [])
               if isinstance(s, dict) and str(s.get("name", "")).strip()]
    triggers = [normalize_trigger(t) for t in raw.get("triggers", []) if isinstance(t, dict)]

    def _strs(key: str) -> list[str]:
        v = raw.get(key) or []
        if isinstance(v, str):
            v = [v]
        return [str(x).strip() for x in v if str(x).strip()]

    # 排除项：统一成有序列表 [{"type": "program"/"keyword", "value": ...}]
    # 旧的 exclude_programs / exclude_keywords 两个列表自动迁移过来
    excludes: list[dict] = []
    raw_ex = raw.get("excludes")
    if isinstance(raw_ex, list):
        for e in raw_ex:
            if not isinstance(e, dict):
                continue
            v = str(e.get("value", "") or "").strip()
            if v:
                t = "keyword" if str(e.get("type", "")) == "keyword" else "program"
                excludes.append({"type": t, "value": v,
                                 "enabled": bool(e.get("enabled", True))})
    else:
        for v in _strs("exclude_programs"):
            excludes.append({"type": "program", "value": v, "enabled": True})
        for v in _strs("exclude_keywords"):
            excludes.append({"type": "keyword", "value": v, "enabled": True})
    return {"scripts": scripts, "triggers": triggers, "excludes": excludes}


def save_macros(data: dict) -> None:
    MACROS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = MACROS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(MACROS_PATH)


def normalize_trigger(t: dict) -> dict:
    """把触发器整理成新格式（老格式自动迁移），返回新 dict。"""
    d = dict(t or {})
    if "conditions" not in d:
        conds = []
        if d.get("use_text", True) and str(d.get("match_text", "") or "").strip():
            conds.append({
                "type": "clipboard_text",
                "compare": "regex" if d.get("regex") else "contains",
                "value": str(d.get("match_text", "") or ""),
                "case_sensitive": bool(d.get("case_sensitive")),
            })
        proc = str(d.get("proc", "") or "").strip()
        if proc:
            conds.append({"type": "proc_name", "compare": "contains", "value": proc})
        d["conditions"] = conds
    if "actions" not in d:
        script = str(d.get("script", "") or "").strip()
        d["actions"] = ([{"type": "run_macro", "value": script}] if script else [])
    d.setdefault("name", "")
    d.setdefault("enabled", True)
    d.setdefault("event", "clipboard")
    ex: list[dict] = []
    for e in (d.get("excludes") or []):
        if not isinstance(e, dict):
            continue
        v = str(e.get("value", "") or "").strip()
        if not v:
            continue
        ex.append({
            "type": "keyword" if str(e.get("type", "")) == "keyword" else "program",
            "value": v,
            "enabled": bool(e.get("enabled", True)),
        })
    d["excludes"] = ex
    for k in ("use_text", "match_text", "regex", "case_sensitive", "proc", "script"):
        d.pop(k, None)
    return d


def _compare(compare: str, subject: str, value: str, case_sensitive: bool = False) -> bool:
    subject = subject or ""
    # 单行输入框里粘贴出来的值可能带换行：正则末尾多一个 \n 会让 $ 永远匹配不上
    value = str(value or "").replace("\r", "").replace("\n", "")
    if compare == "empty":
        return not subject.strip()
    if compare == "not_empty":
        return bool(subject.strip())
    if compare == "regex":
        try:
            return re.search(value, subject, 0 if case_sensitive else re.IGNORECASE) is not None
        except re.error:
            return False
    if compare == "wildcard":
        if case_sensitive:
            return fnmatch.fnmatchcase(subject, value)
        return fnmatch.fnmatchcase(subject.lower(), value.lower())
    s = subject if case_sensitive else subject.lower()
    v = value if case_sensitive else value.lower()
    if compare == "not_contains":
        return v not in s
    if compare == "equals":
        return s == v
    if compare == "not_equals":
        return s != v
    # 默认：包含
    return v in s


def condition_summary(t: dict) -> str:
    """触发器条件的一行摘要，给列表显示用。"""
    parts: list[str] = []
    for c in t.get("conditions", []):
        ct = c.get("type")
        value = str(c.get("value", "") or "")
        name = COND_LABEL.get(ct, ct or "?")
        if ct == "clipboard_text":
            cmp = c.get("compare") or "contains"
            label = COMPARE_NAME.get(cmp, cmp)
            if cmp in ("empty", "not_empty"):
                parts.append(f"{name}{label}")
            else:
                cs = " · 区分大小写" if c.get("case_sensitive") else ""
                parts.append(f"剪贴板文本{label}「{value}」{cs}")
        else:
            parts.append(f"{name}「{value}」" if value else name)
    return " 且 ".join(parts) if parts else "任意文本"


def action_summary(a: dict) -> str:
    typ = a.get("type", "")
    label = ACTION_LABEL.get(typ, typ or "?")
    if typ == "run_macro":
        return f"运行宏：{a.get('value', '')}"
    if typ == "replace_text":
        rgx = "（正则）" if a.get("regex") else ""
        return f"文本替换{rgx}：「{a.get('find', '')}」→「{a.get('repl', '')}」"
    if typ == "append_lines":
        val = str(a.get("value", "") or "")
        return "追加行：" + val.replace("\n", " / ")
    if typ == "add_affix":
        pre = str(a.get("prefix", "") or "")
        suf = str(a.get("suffix", "") or "")
        hp = parse_hist_refs(a.get("hist_prefix", 0))
        hs = parse_hist_refs(a.get("hist_suffix", 0))
        if hp:
            pre = ",".join(ref_label(x) for x in hp)
        if hs:
            suf = ",".join(ref_label(x) for x in hs)
        pl = "（逐行）" if a.get("per_line") else ""
        sep_txt = ""
        if hp or hs:
            sep = a.get("hist_sep", " ")
            sep_txt = f" 分隔「{sep if sep is not None else ' '}」"
        return f"添加前后缀{pl}：前「{pre}」 后「{suf}」{sep_txt}"
    if typ == "notify":
        return f"显示通知：{a.get('value', '')}"
    if typ == "set_text":
        return f"设置输出文本：{a.get('value', '')}"
    if typ == "sleep_ms":
        return f"等候 {a.get('ms', 0)} 毫秒"
    if typ == "hotkey":
        return f"运行热键：{a.get('value', '')}"
    return label


def actions_summary(t: dict) -> str:
    acts = t.get("actions", [])
    if not acts:
        return "（无操作）"
    return "；".join(action_summary(a) for a in acts)


def _hit_excludes(items, text: str, app: str = "") -> bool:
    """排除项命中判断：程序名相同 或 文本包含关键字（enabled=False 的不生效）。"""
    base = os.path.basename(str(app or "")).strip().lower()
    if base.endswith(".exe"):
        base = base[:-4]
    body = (text or "").lower()
    for e in items or []:
        if not isinstance(e, dict):
            continue
        if not bool(e.get("enabled", True)):
            continue          # 关掉开关的排除项不生效
        typ = str(e.get("type", "program"))
        val = str(e.get("value", "") or "").strip()
        if not val:
            continue
        if typ == "program":
            if not base:
                continue
            q = os.path.basename(val).strip().lower()
            if q.endswith(".exe"):
                q = q[:-4]
            if q and q == base:
                return True
        else:
            if val.lower() in body:
                return True
    return False


class MacroEngine:
    """跑宏 + 检查触发器。完全在界面线程里执行（脚本要短小快）。"""

    def __init__(self, write_clipboard=None, notify=None, play_sound=None,
                 adjacent_text=None, history_has=None, list_text=None,
                 item_text=None):
        self._write = write_clipboard
        self._notify = notify
        self._play = play_sound
        # 取相邻历史文本的回调：(原剪贴板文本, ±1) -> 上一条(-1)/下一条(+1) 的正文
        self._adjacent = adjacent_text
        # 取当前列表第 N 行文本的回调（和界面分类/搜索联动，1 = 列表第一行）
        self._list_text = list_text
        # 按条目 ID 取正文的回调（前后缀用 #ID 引用条目）
        self._item_text = item_text
        # 查历史里是否已有某内容，给宏脚本的 in_history(s) 用
        self._history_has = history_has
        self.data = load_macros()
        self._last_written = None  # 刚写回剪贴板的文本：它绕回来时跳过，防自己触发自己
        self._deferred_out = None  # 动作链里宏 set_text 的结果（不直接写剪贴板）
        self.enabled = True        # 全局开关：关掉后触发器不再自动运行
        self._cur_item_id = 0      # 当前捕获对应的历史条目 id（按 id 找相邻条目最稳）
        self._seen: dict[str, int] = {}   # 同一文本被复制了几次（本次运行内累计）
        self._repeat_count = 1     # 当前正在处理的文本是第几次被复制
        self._seen_texts: list[str] = []   # 本次运行内最近复制的文本（按锚点计数用）

    def is_excluded(self, text: str, app: str = "") -> bool:
        """全局排除：程序名匹配 或 文本含某个关键字 -> 所有触发器都不跑。"""
        items = self.data.get("excludes")
        if items is None:
            # 兼容旧格式（两个列表）
            items = ([{"type": "program", "value": v}
                      for v in self.data.get("exclude_programs", [])]
                     + [{"type": "keyword", "value": v}
                        for v in self.data.get("exclude_keywords", [])])
        return _hit_excludes(items, text, app)

    def set_enabled(self, on: bool) -> None:
        """触发器总开关。手动运行宏不受影响，只是触发器不再自动跑。"""
        self.enabled = bool(on)

    def reload(self) -> None:
        self.data = load_macros()

    def scripts(self) -> list[dict]:
        return self.data.setdefault("scripts", [])

    def triggers(self) -> list[dict]:
        return self.data.setdefault("triggers", [])

    def _repeat_count_of(self, anchor: str = "") -> int:
        """给宏脚本的 repeat_count()。

        不传参数：当前这段文本第几次被复制（首次=1）。
        传锚点：本次运行里含该锚点的文本一共被复制了几次（按包含算）。
        """
        key = str(anchor or "")
        if not key:
            return int(self._repeat_count)
        return sum(1 for t in self._seen_texts if key in t)

    def _reset_repeat_count(self, anchor: str = "") -> None:
        """把 repeat_count 的计数清零。传锚点只清含这个锚点的文本。"""
        key = str(anchor or "")
        if not key:
            self._seen.clear()
            self._seen_texts.clear()
            self._repeat_count = 1
            return
        self._seen_texts = [t for t in self._seen_texts if key not in t]

    def _say(self, msg: str) -> None:
        logging.info("宏: %s", msg)
        if self._notify is not None:
            try:
                self._notify(msg)
            except Exception:
                pass

    def _set_clipboard(self, s) -> None:
        """给宏用的 set_text(s)：写剪贴板，并记下写的内容防自己触发自己。"""
        text = str(s)
        self._last_written = text
        if self._write is not None:
            self._write(text)

    def run_script(self, name: str, text: str = "",
                   defer: bool = False) -> tuple[bool, str]:
        """运行指定名字的宏。返回 (成功, 报错文本)。

        defer=True 时宏里的 set_text 不直接写剪贴板，而是把结果放到
        self._deferred_out 交给动作链继续往下走（工作流：先清洗，再加前后缀），
        最后整条链跑完才写一次剪贴板、只留一条历史。
        """
        script = next((s for s in self.scripts() if s.get("name") == name), None)
        if script is None:
            return False, f"找不到宏「{name or '（未指定）'}」"
        self._deferred_out = None

        def _set(s):
            t = str(s)
            if defer:
                self._deferred_out = t
            else:
                self._set_clipboard(t)

        def _in_history(s) -> bool:
            t = str(s)
            if not t or self._history_has is None:
                return False
            try:
                return bool(self._history_has(t))
            except Exception:
                logging.exception("宏查历史失败")
                return False

        env = {
            "__name__": "__macro__",
            "text": text,
            "get_text": winutil.clipboard_text,
            "set_text": _set,
            "in_history": _in_history,
            "repeat_count": self._repeat_count_of,
            "reset_repeat_count": self._reset_repeat_count,
            "notify": self._say,
        }
        try:
            exec(compile(str(script.get("code") or ""), f"<宏 {name}>", "exec"), env)
            return True, ""
        except Exception as e:
            logging.exception("宏「%s」执行出错", name)
            return False, f"{type(e).__name__}: {e}"

    def on_clipboard(self, text: str, app: str = "", title: str = "",
                     hwnd: int = 0, item_id: int = 0) -> None:
        """剪贴板捕获到文本时调用：挨个触发器看要不要执行。"""
        self._cur_item_id = int(item_id or 0)
        if not self.enabled or not text:
            return
        if self._last_written is not None and text == self._last_written:
            # 这就是宏刚才写回的内容，别循环触发
            self._last_written = None
            return
        if self.is_excluded(text, app):
            return      # 全局排除：来自这些程序 / 含这些关键字的文本一律不跑触发器
        # 记下这段文本被复制了几次：首次=1，同内容再复制=2、3…（给 repeat_count() 用）
        if len(self._seen) > 2000:
            self._seen.clear()
        self._repeat_count = int(self._seen.get(text, 0)) + 1
        self._seen[text] = self._repeat_count
        self._seen_texts.append(text)
        if len(self._seen_texts) > 500:
            del self._seen_texts[:100]
        ctx = {"app": app, "title": title, "hwnd": int(hwnd or 0)}
        for t in list(self.triggers()):
            if not self._matches(t, text, ctx):
                continue
            self._run_actions(t, text)
            if self._last_written is not None:
                break      # 已经改了剪贴板，后面的触发器不再跑了

    @staticmethod
    def _matches(t: dict, text: str, ctx: dict) -> bool:
        if not t.get("enabled", True):
            return False
        # 这个触发器自己的独立排除：命中就不跑它，别的触发器不受影响
        if _hit_excludes(t.get("excludes") or [], text, str(ctx.get("app") or "")):
            return False
        for c in t.get("conditions", []) or []:
            ctype = c.get("type")
            cmp = c.get("compare") or "contains"
            value = str(c.get("value", "") or "")
            cs = bool(c.get("case_sensitive"))
            if ctype == "clipboard_text":
                if not _compare(cmp, text, value, cs):
                    return False
            elif ctype == "proc_name":
                subj = str(ctx.get("app") or "").strip()
                val = value.strip()
                if val.lower().endswith(".exe"):
                    val = val[:-4]
                if subj.lower().endswith(".exe"):
                    subj = subj[:-4]
                if not _compare(cmp, subj, val, False):
                    return False
            elif ctype == "cmdline":
                if "cmdline" not in ctx:
                    hwnd = int(ctx.get("hwnd") or 0)
                    ctx["cmdline"] = (winutil.process_cmdline(winutil.window_pid(hwnd))
                                      if hwnd else "")
                if not _compare(cmp, str(ctx.get("cmdline") or ""), value, cs):
                    return False
            elif ctype == "window_title":
                if not _compare(cmp, str(ctx.get("title") or ""), value, cs):
                    return False
            elif ctype == "window_class":
                if "wclass" not in ctx:
                    hwnd = int(ctx.get("hwnd") or 0)
                    ctx["wclass"] = winutil.window_class(hwnd) if hwnd else ""
                if not _compare(cmp, str(ctx.get("wclass") or ""), value, cs):
                    return False
        return True

    def _run_actions(self, t: dict, text: str) -> None:
        acts = t.get("actions", []) or []
        tname = t.get("name") or "未命名"
        if not acts:
            return
        cur = text
        rewrite = False
        for a in acts:
            typ = a.get("type")
            if typ == "run_macro":
                name = str(a.get("value", "") or "")
                ok, err = self.run_script(name, cur, defer=True)
                if ok:
                    self._say(f"触发器「{tname}」运行了宏「{name}」")
                    # 宏里 set_text 的结果交回流程，后面的动作接着处理
                    if self._deferred_out is not None:
                        cur = self._deferred_out
                else:
                    self._say(f"宏「{name}」执行失败：{err}")
            elif typ == "add_affix":
                pre = str(a.get("prefix", "") or "")
                suf = str(a.get("suffix", "") or "")
                hp_list = parse_hist_refs(a.get("hist_prefix", 0))
                hs_list = parse_hist_refs(a.get("hist_suffix", 0))
                special = bool(a.get("special", False))
                sep = a.get("hist_sep", " ")
                sep = " " if sep is None else str(sep)
                if special:
                    sep = sep.replace("\\n", "\n").replace("\\t", "\t")
                use_hist = (bool(hp_list or hs_list)
                            and (self._list_text is not None
                                 or self._adjacent is not None
                                 or self._item_text is not None))
                if use_hist:
                    cache = {}

                    def _hist_content(tok: str) -> str:
                        tok = str(tok)
                        if tok not in cache:
                            try:
                                if tok.startswith("#"):
                                    # #ID：按条目 ID 直接取正文
                                    if self._item_text is not None:
                                        cache[tok] = str(
                                            self._item_text(int(tok[1:])) or "")
                                    else:
                                        cache[tok] = ""
                                elif self._list_text is not None:
                                    # 第 N 条 = 当前列表第 N 行（跟界面分类/搜索一致）
                                    cache[tok] = str(self._list_text(int(tok)) or "")
                                else:
                                    step = max(0, int(tok) - 1)
                                    cache[tok] = str(
                                        self._adjacent(text, step, self._cur_item_id) or "")
                            except Exception:
                                cache[tok] = ""
                        return cache[tok]

                    def _join_hist(line: str) -> str:
                        # 前缀侧按填写顺序排在前面，当前文本在中间，后缀侧按填写顺序排在后面
                        parts = [_hist_content(i) for i in hp_list]
                        parts.append(line)
                        parts.extend(_hist_content(i) for i in hs_list)
                        parts = [p for p in parts if p != ""]
                        return sep.join(parts)

                    if a.get("per_line"):
                        cur = "\n".join(
                            (_join_hist(ln) if ln.strip() else ln)
                            for ln in cur.splitlines())
                    else:
                        cur = _join_hist(cur)
                else:
                    # 前缀/后缀里可写 {上一条} / {下一条}：用相邻历史条目的内容替换
                    if ("{上一条}" in pre or "{下一条}" in pre
                            or "{上一条}" in suf or "{下一条}" in suf):
                        cache = {}

                        def _adj(step: int) -> str:
                            if step not in cache:
                                try:
                                    cache[step] = str(
                                        self._adjacent(text, step, self._cur_item_id) or "")
                                except Exception:
                                    cache[step] = ""
                            return cache[step]

                        pre = pre.replace("{上一条}", _adj(-1)).replace("{下一条}", _adj(1))
                        suf = suf.replace("{上一条}", _adj(-1)).replace("{下一条}", _adj(1))
                    # 已经有这个前缀/后缀就不重复加（例如正文本来就从 (ゲームCG) 开头）
                    pk = pre.strip()
                    sk = suf.strip()

                    def _affix_one(line: str) -> str:
                        if pk and not line.startswith(pk):
                            line = pre + line
                        elif pre and not pk and not line.startswith(pre):
                            line = pre + line
                        if sk and not line.endswith(sk):
                            line = line + suf
                        elif suf and not sk and not line.endswith(suf):
                            line = line + suf
                        return line

                    if a.get("per_line"):
                        # 逐行模式：多行文本每一行都加前缀/后缀（批量整理资源名用）
                        cur = "\n".join(
                            (_affix_one(ln) if ln.strip() else ln)
                            for ln in cur.splitlines())
                    else:
                        cur = _affix_one(cur)
            elif typ == "append_lines":
                add = str(a.get("value", "") or "")
                if add:
                    # 另起一行追加在原文后面；已经有同样的结尾就不重复加
                    if cur == add or cur.endswith("\n" + add):
                        pass
                    elif not cur:
                        cur = add
                    else:
                        cur = cur + ("" if cur.endswith("\n") else "\n") + add
            elif typ == "erase_text":
                cur = ""
            elif typ == "replace_text":
                find = str(a.get("find", "") or "")
                repl = str(a.get("repl", "") or "")
                if not find:
                    continue
                cs = bool(a.get("case_sensitive", True))
                if a.get("regex"):
                    try:
                        cur = re.sub(find, repl, cur, 0 if cs else re.IGNORECASE)
                    except re.error as e:
                        self._say(f"文本替换正则错误：{e}")
                elif cs:
                    cur = cur.replace(find, repl)
                else:
                    cur = re.sub(re.escape(find), lambda _m, r=repl: r, cur,
                                 flags=re.IGNORECASE)
            elif typ == "strip_formats":
                # 回写剪贴板本来就只写纯文本：标记重写一次，哪怕文字没变
                # 也当作一次结果写入剪贴板并生成历史条目
                rewrite = True
                continue
            elif typ == "notify":
                msg = str(a.get("value", "") or "")
                if msg:
                    self._say(msg)
            elif typ == "show_change":
                flat = " ".join(cur.split())[:50] or "（空）"
                self._say(f"剪贴板文本已更改：{flat}")
            elif typ == "play_sound":
                if self._play is not None:
                    try:
                        self._play()
                    except Exception:
                        logging.exception("宏播放声音失败")
            elif typ == "sleep_ms":
                try:
                    ms = max(0, min(60000, int(a.get("ms", 0))))
                except Exception:
                    ms = 0
                if ms:
                    time.sleep(ms / 1000.0)
            elif typ == "hotkey":
                combo = str(a.get("value", "") or "").strip()
                if combo and not winutil.send_hotkey(combo):
                    self._say(f"运行热键失败：{combo}")
            elif typ == "set_text":
                cur = str(a.get("value", "") or "").replace("{text}", cur)
        if (cur != text or rewrite) and cur != self._last_written:
            self._set_clipboard(cur)
