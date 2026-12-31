"""对 LLM 对话 Provider 子类的 text_chat / text_chat_stream 施加纯旁路记录包装。

不依赖 AstrBot 顶层包，便于独立测试。包装只读取响应中的 TokenUsage 与调用栈来源，
不修改请求、返回值或异常流；所有包装与卸载统一通过模块级注册表精确还原。
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import time
from typing import Any, Callable

from ledger import RingLedger, make_record

WRAP_FLAG = "__llm_ledger_wrapped__"
_ORIG_ATTR = "_llm_ledger_original"
# (所属类, 属性名, 原函数, 包装函数)
_REGISTRY: list[tuple[type, str, Callable, Callable]] = []


def _iter_subclasses(base: type) -> list[type]:
    out: list[type] = []
    for sub in base.__subclasses__():
        out.append(sub)
        out.extend(_iter_subclasses(sub))
    return out


def _preload_builtin_sources() -> None:
    for mod in (
        "astrbot.core.provider.sources.openai_source",
        "astrbot.core.provider.sources.anthropic_source",
        "astrbot.core.provider.sources.gemini_source",
    ):
        try:
            __import__(mod)
        except Exception:
            pass


def _labels(inst: Any) -> tuple[str, str]:
    cfg = getattr(inst, "provider_config", None)
    if not isinstance(cfg, dict):
        cfg = {}
    provider_id = str(cfg.get("id") or getattr(inst, "provider_id", "") or type(inst).__name__)
    model = str(
        getattr(inst, "model", "") or cfg.get("model") or getattr(inst, "model_name", "") or ""
    )
    return provider_id, model


def _caller_label(max_depth: int = 45) -> str:
    plugin_frame = ""
    internal_label = "agent:main_llm"
    frame = inspect.currentframe()
    depth = 0
    while frame is not None and depth < max_depth:
        depth += 1
        mod_file = str(frame.f_code.co_filename or "").replace("\\", "/")
        func = frame.f_code.co_name
        frame = frame.f_back
        if (
            "llm_ledger" in mod_file
            or "/provider/" in mod_file
            or mod_file.endswith("/star/context.py")
        ):
            continue
        if "/data/plugins/" in mod_file:
            tail = mod_file.split("/data/plugins/", 1)[1]
            parts = tail.split("/")
            plugin = parts[0]
            if plugin.startswith("astrbot_plugin_"):
                plugin = plugin[len("astrbot_plugin_"):]
            plugin_frame = f"plugin:{plugin}:{func}"[:100]
            continue
        if (
            "tool_loop_agent_runner" in mod_file
            or "/agent/" in mod_file
            or "agent_sub_stages" in mod_file
        ):
            internal_label = f"agent:{func}"[:100]
    return plugin_frame or internal_label


def _usage_of(resp: Any) -> Any:
    return getattr(resp, "usage", None) if resp is not None else None


def _wrap_provider_class(cls: type, ledger: RingLedger) -> int:
    added = 0
    for attr in ("text_chat", "text_chat_stream"):
        orig = cls.__dict__.get(attr)
        if orig is None or getattr(orig, "__isabstractmethod__", False):
            continue
        if getattr(orig, WRAP_FLAG, False):
            continue

        if attr == "text_chat":

            @functools.wraps(orig)
            async def wrapped_text_chat(self, *args, __orig=orig, **kwargs):
                t0 = time.monotonic()
                src = _caller_label()
                try:
                    resp = await __orig(self, *args, **kwargs)
                except Exception as exc:
                    provider_id, model = _labels(self)
                    rec = make_record(
                        provider=provider_id, model=model, src=src,
                        ms=int((time.monotonic() - t0) * 1000), ok=False,
                        err=f"{type(exc).__name__}: {exc}",
                    )
                    await asyncio.to_thread(ledger.write, rec)
                    raise
                provider_id, model = _labels(self)
                rec = make_record(
                    provider=provider_id, model=model, src=src,
                    ms=int((time.monotonic() - t0) * 1000), ok=True, usage=_usage_of(resp),
                )
                await asyncio.to_thread(ledger.write, rec)
                return resp

            wrapped_fn = wrapped_text_chat
        else:

            def wrapped_stream(self, *args, __orig=orig, **kwargs):
                t0 = time.monotonic()
                src = _caller_label()
                result = __orig(self, *args, **kwargs)

                async def _iterate(gen):
                    usage = None
                    err_text = ""
                    ok_flag = True
                    try:
                        async for chunk in gen:
                            u = _usage_of(chunk)
                            if u is not None:
                                usage = u
                            yield chunk
                    except Exception as exc:
                        ok_flag = False
                        err_text = f"{type(exc).__name__}: {exc}"
                        raise
                    finally:
                        provider_id, model = _labels(self)
                        rec = make_record(
                            provider=provider_id, model=model, src=src,
                            ms=int((time.monotonic() - t0) * 1000), ok=ok_flag,
                            usage=usage, err=err_text,
                        )
                        try:
                            await asyncio.to_thread(ledger.write, rec)
                        except Exception:
                            pass

                async def _run_coro(coro):
                    try:
                        inner = await coro
                    except Exception as exc:
                        provider_id, model = _labels(self)
                        rec = make_record(
                            provider=provider_id, model=model, src=src,
                            ms=int((time.monotonic() - t0) * 1000), ok=False,
                            err=f"{type(exc).__name__}: {exc}",
                        )
                        await asyncio.to_thread(ledger.write, rec)
                        raise
                    if inspect.isasyncgen(inner):
                        return _iterate(inner)
                    return inner

                if inspect.isasyncgen(result):
                    return _iterate(result)
                if inspect.iscoroutine(result):
                    return _run_coro(result)
                return result

            wrapped_fn = wrapped_stream

        setattr(wrapped_fn, WRAP_FLAG, True)
        setattr(wrapped_fn, _ORIG_ATTR, orig)
        setattr(cls, attr, wrapped_fn)
        _REGISTRY.append((cls, attr, orig, wrapped_fn))
        added += 1
    return added


def _hook_provider_manager(manager: Any, base_cls: type, ledger: RingLedger) -> int:
    """Wrap Manager.load_provider so providers loaded after plugin init also get covered."""
    mgr_cls = type(manager)
    orig_load = mgr_cls.__dict__.get("load_provider")
    if orig_load is None or getattr(orig_load, WRAP_FLAG, False):
        return 0

    @functools.wraps(orig_load)
    async def wrapped_load_provider(self, *args, **kwargs):
        before_ids = {id(p) for p in (getattr(self, "provider_insts", None) or [])}
        res = await orig_load(self, *args, **kwargs)
        after = getattr(self, "provider_insts", None) or []
        for inst in after:
            if id(inst) not in before_ids and isinstance(inst, base_cls):
                _wrap_provider_class(type(inst), ledger)
        return res

    setattr(wrapped_load_provider, WRAP_FLAG, True)
    setattr(wrapped_load_provider, _ORIG_ATTR, orig_load)
    setattr(mgr_cls, "load_provider", wrapped_load_provider)
    _REGISTRY.append((mgr_cls, "load_provider", orig_load, wrapped_load_provider))
    return 1


def install_ledger_hooks(
    ledger: RingLedger, base_provider_cls: type, provider_manager: Any = None
) -> dict[str, int]:
    uninstall_ledger_hooks()
    _preload_builtin_sources()
    wrapped_count = 0
    for cls in _iter_subclasses(base_provider_cls):
        wrapped_count += _wrap_provider_class(cls, ledger)
    if provider_manager is not None:
        for inst in getattr(provider_manager, "provider_insts", None) or []:
            if isinstance(inst, base_provider_cls):
                wrapped_count += _wrap_provider_class(type(inst), ledger)
        wrapped_count += _hook_provider_manager(provider_manager, base_provider_cls, ledger)
    return {"wrapped": wrapped_count}


def uninstall_ledger_hooks() -> None:
    for cls, attr, orig, wrapped_fn in reversed(_REGISTRY):
        if cls.__dict__.get(attr) is wrapped_fn:
            setattr(cls, attr, orig)
    _REGISTRY.clear()
